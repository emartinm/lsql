"""
Copyright Enrique Martín <emartinm@ucm.es> 2020
Functions that process HTTP connections
"""

import io
from datetime import datetime, timedelta

from django.conf import settings
from django.contrib.admin.views.decorators import staff_member_required
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import Group
from django.db import connection
from django.http import (
    FileResponse,
    HttpResponseForbidden,
    HttpResponseRedirect,
    JsonResponse,
)
from django.http.response import HttpResponse, HttpResponseNotFound
from django.shortcuts import get_object_or_404, render
from django.template.exceptions import TemplateDoesNotExist
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils.translation import gettext, ngettext
from django.utils.translation import gettext_lazy as _
from django.views.decorators.http import require_POST
from logzero import logger
from pyexcel_ods3 import save_data

from .exceptions import ExecutorException
from .feedback import compile_error_to_html_table, filter_expected_db
from .forms import (
    CollectionFilterForm,
    DownloadRankingForm,
    ResultStaffForm,
    ResultStudentForm,
    ShowSubmissionsForm,
    SubmitForm,
)
from .models import (
    AchievementDefinition,
    Collection,
    Hint,
    NumSubmissionsProblemsAchievementDefinition,
    ObtainedAchievement,
    Problem,
    Submission,
    UsedHint,
)
from .oracle_driver import OracleExecutor
from .statistics import (
    TABLE_VERDICTS,
    participation_per_group,
    student_submissions,
    submission_count,
    submissions_by_day,
    submissions_per_problem,
)
from .status import CHECKS, executor_status
from .types import OracleStatusCode, ProblemType, VerdictCode

# TRANSLATIONS #
# To translate the code to another language you need to create the translation file:
# 1) $ django-admin makemessages -l en
#    where "en" is the English language code.
# 2) Complete the msgstr in lsql/locale/en/LC_MESSAGES/django.po with the new translations.
# 3) $ django-admin compilemessages
#
# If the msgstr is empty, it will use the msgid instead. 2) Use these commands everytime you add a new translation
# outside the translation file. It won't remove existing translations.
# FOR WINDOWS: https://mlocati.github.io/articles/gettext-iconv-windows.html is necessary to execute the commands.


####################
# Helper functions #
####################


def get_subclass_problem(problem_id):
    """Look for problem 'pk' in the different child classes of Problem"""
    queryset = Problem.objects.filter(pk=problem_id).select_subclasses()
    return None if len(queryset) == 0 else queryset[0]


def first_day_of_course(init_course: datetime) -> datetime:
    """Returns the first day of the academic year"""
    first_day = datetime(init_course.year, 9, 1).astimezone()
    if 1 <= init_course.month < 9:
        first_day = datetime(init_course.year - 1, 9, 1).astimezone()
    return first_day


def period_or_current_course(start, end):
    """Datetimes that cover completely the days from 'start' to 'end'. By default, from the first day of the current
    course until today"""
    start = (
        first_day_of_course(datetime.today())
        if start is None
        else datetime(year=start.year, month=start.month, day=start.day)
    )
    end = datetime.today() if end is None else end
    # Extends 'end' to 23:59:59 to cover today's latest submissions. Otherwise, ranking is not
    # updated until next day (as plain dates have time 00:00:00)
    return start.astimezone(), datetime(end.year, end.month, end.day, 23, 59, 59).astimezone()


def check_if_get_achievement(user, verdict):
    """Check if the user get some achievement and return a list of obtained achievements"""
    obtained_achievements = []
    if verdict == VerdictCode.AC:
        for ach in AchievementDefinition.objects.all().select_subclasses():
            if ach.check_and_save(user):
                obtained_achievements.append(ach)

    # If the verdict != AC (correct) only can get a NumSubmissionsProblemsAchievementDefinition
    else:
        for ach in NumSubmissionsProblemsAchievementDefinition.objects.all():
            if ach.check_and_save(user):
                obtained_achievements.append(ach)

    return obtained_achievements


##############
#   Views    #
##############


def index(_):
    """Redirect root access to collections"""
    return HttpResponseRedirect(reverse("judge:collections"))


@login_required
def help_page(request):
    """Shows help page, first the one for the request language and, if it doesn't exist,
    the one for the default language
    """
    try:
        return render(request, "help." + request.LANGUAGE_CODE + ".html")
    except TemplateDoesNotExist:
        return render(request, "help." + settings.LANGUAGE_CODE + ".html")


@login_required
def show_result(request, collection_id):
    """Show the ranking of a group for collection_id.
    If the user is staff then it receives the following GET parameters:
      * group = Group ID (optional). If not set, use the first group in the system
      * start = date YYYY-MM-DD (optional). If not set, first day of the current course
      * end = date YYYY-MM-DD (optional). If not set, today
    If the user is standard, then it receives the following GET parameter:
      * group = Group ID (optional). If not set, use the first group of the user
    """
    collection = get_object_or_404(Collection, pk=collection_id)
    if not request.user.is_staff and not collection.visible:
        # Students cannot access ranking of a hidden collection
        return HttpResponseForbidden("Forbidden")
    result_staff_form = ResultStaffForm(request.GET)
    result_student_form = ResultStudentForm(request.GET)

    if request.user.is_staff and result_staff_form.is_valid():
        available_groups = Group.objects.all().order_by("name")
        group_id = result_staff_form.cleaned_data.get("group")
        start = result_staff_form.cleaned_data.get("start")
        end = result_staff_form.cleaned_data.get("end")
    elif not request.user.is_staff and result_student_form.is_valid():
        available_groups = request.user.groups.all().order_by("name")
        group_id = result_student_form.cleaned_data["group"]
        start, end = None, None
    elif request.user.is_staff and not result_staff_form.is_valid():
        # Error 404 with all the validation errors as HTML
        return HttpResponseNotFound(str(result_staff_form.errors))
    elif not result_student_form.is_valid():
        # Error 404 with all the validation errors as HTML
        return HttpResponseNotFound(str(result_student_form.errors))

    # Show only groups with students
    available_groups = [g for g in available_groups if len(g.user_set.filter(is_staff=False)) > 0]
    if not available_groups:
        return render(
            request,
            "generic_error_message.html",
            {"error": [_("¡Lo sentimos! No existe ningún grupo para ver la clasificación")]},
        )
    if group_id is None:
        group_id = available_groups[0].pk
    group = get_object_or_404(Group, pk=group_id)
    if group not in available_groups:
        return HttpResponseForbidden("Forbidden")

    start, end = period_or_current_course(start, end)
    ranking = collection.ranking(start, end, group)
    return render(
        request,
        "results.html",
        {
            "collection": collection,
            "groups": available_groups,
            "current_group": group,
            "end_date": end,
            "start_date": start,
            "ranking": ranking,
        },
    )


@login_required
def show_results(request):
    """Shows the links to enter the ranking of each collection. Hides non-visible collections for students"""
    if request.user.is_staff:
        cols = Collection.objects.all().order_by("position", "-creation_date")
    else:
        cols = Collection.objects.filter(visible=True).order_by("position", "-creation_date")
    return render(request, "result.html", {"results": cols})


@login_required
def show_collections(request):
    """Show all the collections. Teachers can view all collections, whereas students can only
    view "visible" collections.
    If the parameter "group=X" is passed, only shows those collections authored by
    teachers in group X.
    """
    col_form = CollectionFilterForm(request.GET)
    if not col_form.is_valid():
        return HttpResponseNotFound(str(col_form.errors))

    group_id = col_form.cleaned_data.get("group")
    if group_id is None:
        authors = get_user_model().objects.filter(is_staff=True)
        group_name = ""
    else:
        authors = get_object_or_404(Group, pk=group_id).user_set.filter(is_staff=True)
        group_name = get_object_or_404(Group, pk=group_id).name

    if request.user.is_staff:
        # Teachers see all collections, even those not visible
        cols = Collection.objects.filter(author__in=authors).order_by("position", "-creation_date")
    else:
        cols = Collection.objects.filter(visible=True, author__in=authors).order_by("position", "-creation_date")
    for collection in cols:
        # Templates can only invoke nullary functions or access object attribute, so we store
        # the number of problems solved by the user in an attribute
        collection.num_solved = collection.num_solved_by_user(request.user)

    filter_groups = {
        group for teacher in get_user_model().objects.filter(is_staff=True) for group in teacher.groups.all()
    }
    return render(
        request,
        "collections.html",
        {"collections": cols, "filter_groups": filter_groups, "group_name": group_name},
    )


@login_required
def show_collection(request, collection_id):
    """Shows a collection"""
    collection = get_object_or_404(Collection, pk=collection_id)
    if not request.user.is_staff and not collection.visible:
        # Students cannot access hidden collections
        return HttpResponseForbidden("Forbidden")
    # New attribute to store the list of problems and include the number of submission in each problem
    collection.problem_list = collection.problems()
    for problem in collection.problem_list:
        problem.num_submissions = problem.num_submissions_by_user(request.user)
        problem.solved = problem.solved_by_user(request.user)
    return render(request, "collection.html", {"collection": collection})


@login_required
def show_problem(request, problem_id):
    """Shows a problem statement page"""
    problem = get_object_or_404(Problem, pk=problem_id)
    if not request.user.is_staff and not problem.collection.visible:
        # Students cannot access problem in hidden collections
        return HttpResponseForbidden("Forbidden")
    # Look for problem pk in all the Problem classes
    problem = get_subclass_problem(problem_id)
    # Stores the flag in an attribute so that the template can use it
    problem.solved = problem.solved_by_user(request.user)
    # The editor starts with the last submission, ignoring those without code because it was not valid
    last_submission = (
        Submission.objects.filter(problem=problem, user=request.user).exclude(code="").order_by("-pk").first()
    )
    problem.last_code = last_submission.code if last_submission else ""
    # Filter the expected result to display it
    problem.show_added, problem.show_modified, problem.show_removed = filter_expected_db(
        problem.expected_result[0], problem.initial_db[0]
    )
    # Extends problem with hint information
    problem.available_hints = Hint.objects.filter(problem=problem).order_by("num_submit").count()
    problem.used_hints = (
        UsedHint.objects.filter(user=request.user)
        .filter(hint_definition__problem=problem)
        .order_by("request_date")
    )
    problem.used = len(problem.used_hints)
    return render(request, problem.template(), {"problem": problem})


@login_required
def show_submissions(request):
    """Shows all the submissions of one user, for some problem in a time window. Staff member
    can see any submission, students only their own.
    A request receives the following GET parameters:
     * problem_id (number, optional)
     * user_id (number, optional)
     * start (date YYYY-MM-DD, optional)
     * end (date YYYY-MM-DD, optional)
    """
    form = ShowSubmissionsForm(request.GET)
    if form.is_valid():
        problem_id = form.cleaned_data.get("problem_id")
        problem = get_object_or_404(Problem, pk=problem_id) if problem_id is not None else None
        user_id = form.cleaned_data.get("user_id")
        user = get_object_or_404(get_user_model(), id=user_id) if user_id is not None else request.user
        if not request.user.is_staff and user != request.user:
            return HttpResponseForbidden("Forbidden")
        start_form = form.cleaned_data.get("start")
        start = (
            datetime(start_form.year, start_form.month, start_form.day)
            if start_form is not None
            else datetime(1950, 1, 1)
        )  # Very old date as default start
        end_form = form.cleaned_data.get("end")
        end = datetime(end_form.year, end_form.month, end_form.day) if end_form is not None else datetime.today()
        if problem is not None:
            subs = Submission.objects.filter(
                user=user,
                problem=problem.id,
                creation_date__range=[start.astimezone(), end.astimezone() + timedelta(days=1)],
            ).order_by("-pk")
        else:
            subs = Submission.objects.filter(
                user=user,
                creation_date__range=[start.astimezone(), end.astimezone() + timedelta(days=1)],
            ).order_by("-pk")
    else:
        return HttpResponseNotFound(str(form.errors))
    return render(request, "submissions.html", {"submissions": subs, "user": user})


@login_required
def show_achievements(request, user_id):
    """Achievements page"""
    user = get_object_or_404(get_user_model(), id=user_id)  # 404 if user doesn't exist
    achievements_locked = []
    achievements_unlocked = ObtainedAchievement.objects.filter(user=user)
    achievements_definitions_unlocked = ObtainedAchievement.objects.filter(user=user).values_list(
        "achievement_definition", flat=True
    )
    all_achievements_definitions = AchievementDefinition.objects.values_list("pk", flat=True)
    achievements_locked_pk = all_achievements_definitions.difference(achievements_definitions_unlocked)
    for identifier in achievements_locked_pk:
        ach = AchievementDefinition.objects.get(pk=identifier)
        achievements_locked.append(ach)
    return render(
        request,
        "achievements.html",
        {
            "locked": achievements_locked,
            "unlocked": achievements_unlocked,
            "username": user.username,
        },
    )


@login_required
def show_hints(request):
    """Used hints page"""
    dic = {}
    hints = UsedHint.objects.filter(user=request.user.pk).order_by("request_date")
    for hint in hints:
        if hint.hint_definition.problem.pk in dic:
            dic[hint.hint_definition.problem.pk].append(hint)
        else:
            dic[hint.hint_definition.problem.pk] = [hint]
    return render(request, "hints.html", {"hints": dic})


@login_required
def show_submission(request, submission_id):
    """Shows a submission of the current user"""
    submission = get_object_or_404(Submission, pk=submission_id)
    if submission.user != request.user and not request.user.is_staff:
        return HttpResponseForbidden("Forbidden")
    return render(request, "submission.html", {"submission": submission})


@login_required
def download_submission(request, submission_id):
    """Return a script with the submission code"""
    submission = get_object_or_404(Submission, pk=submission_id)
    if submission.user != request.user and not request.user.is_staff:
        return HttpResponseForbidden("Forbidden")
    response = HttpResponse()
    response["Content-Type"] = "application/sql"
    response["Content-Disposition"] = "attachment; filename=code.sql"
    response.write(submission.code)
    return response


@login_required
def download(_, problem_id):
    """Returns a script with the SQL code for creation and insertion"""
    problem = get_object_or_404(Problem, pk=problem_id)
    response = HttpResponse()
    response["Content-Type"] = "application/sql"
    response["Content-Disposition"] = "attachment; filename=create_insert.sql"
    response.write(problem.create_sql + "\n\n" + problem.insert_sql_list()[0])
    return response


def extend_dictionary_with_des(data, problem, code, ignore_errors=False):
    """Extend the data that answers a submission with DES feedback (if needed). Use ignore_errors when Oracle
    has accepted the code, as DES errors would only show that DES does not support it
    """
    if problem.problem_type() in [ProblemType.SELECT, ProblemType.DML]:
        messages_raw = problem.get_des_messages_solution(code, ignore_errors)
        # Extends the snippet to mark the position of the error and also extract line and column
        messages = []
        for error_code, msg, snippet in messages_raw:
            if snippet and problem.problem_type() == ProblemType.SELECT:
                len_last_line = len(snippet.strip().split("\n")[-1])
                num_line = len(snippet.strip().split("\n"))
                snippet += "." * len_last_line + "^^^"
                line_col = (num_line, len_last_line)
            else:
                line_col = None
            messages.append((error_code, msg, snippet, line_col))
        # We strip to avoid submitting empty strings
        data["des"] = render_to_string("feedback_des.html", {"des_msgs": messages}).strip()


def first_message_from_errordict(errordict):
    """Returns the first error message from an ErrorDict as a string 'key: message'"""
    key = list(errordict.keys())[0]
    line = errordict[key][0]
    return f"{key}: {line}"


@login_required
@require_POST
def submit(request, problem_id):
    """Process a user submission. The POST request contains the following parameters:
    * code: (string, required): code to be assessed
    """
    # Error 404 if there is no Problem 'pk'
    general_problem = get_object_or_404(Problem, pk=problem_id)
    problem = get_subclass_problem(problem_id)
    submit_form = SubmitForm(request.POST)
    data = {
        "verdict": VerdictCode.IE,
        "title": VerdictCode.IE.label,
        "message": VerdictCode.IE.message(),
        "feedback": "",
        "des": "",
    }
    code = ""
    if submit_form.is_valid():
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_try_advisory_lock(%s)", [request.user.pk])
            (lock_acquired,) = cursor.fetchone()
        if not lock_acquired:
            # Another submission from this user is still being judged: reject instead of
            # piling another sandboxed Oracle user onto the shared admin-connection pool
            return HttpResponse(status=429)
        try:
            try:
                # AC or WA
                code = submit_form.cleaned_data["code"]
                logger.debug("Checking submission to problem PK=%s. Code: %s", problem_id, code)
                data["verdict"], data["feedback"] = problem.judge(code, OracleExecutor.get())
                data["title"] = data["verdict"].label
                data["message"] = data["verdict"].message()
                extend_dictionary_with_des(data, problem, code, ignore_errors=True)  # Check DES if needed
            except ExecutorException as excp:
                # Exceptions when judging: RE, TLE, VE or IE
                if excp.error_code == OracleStatusCode.EXECUTE_USER_CODE:
                    data["verdict"] = VerdictCode.RE
                    data["title"] = VerdictCode.RE.label
                    data["message"] = VerdictCode.RE.message()
                    data["feedback"] = (
                        f"{excp.statement} --> {excp.message}"
                        if problem.problem_type() == ProblemType.FUNCTION
                        else excp.message
                    )
                    data["position"] = excp.position
                    data["position_msg"] = _("Posición: línea {row}, columna {col}").format(
                        row=excp.position[0] + 1, col=excp.position[1] + 1
                    )
                    extend_dictionary_with_des(data, problem, code)  # Check DES if needed
                elif excp.error_code == OracleStatusCode.TLE_USER_CODE:
                    data["verdict"] = VerdictCode.TLE
                    data["title"] = VerdictCode.TLE.label
                    data["message"] = VerdictCode.TLE.message()
                    extend_dictionary_with_des(data, problem, code, ignore_errors=True)  # Check DES if needed
                elif excp.error_code == OracleStatusCode.NUMBER_STATEMENTS:
                    data["verdict"] = VerdictCode.VE
                    data["title"] = VerdictCode.VE.label
                    data["message"] = VerdictCode.VE.message(problem)
                    data["feedback"] = ""  # Feedback not needed
                elif excp.error_code == OracleStatusCode.COMPILATION_ERROR:
                    data["verdict"] = VerdictCode.WA
                    data["title"] = VerdictCode.WA.label
                    data["message"] = VerdictCode.WA.message()
                    data["feedback"] = compile_error_to_html_table(excp.message)
        finally:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_unlock(%s)", [request.user.pk])
    else:
        data["verdict"] = VerdictCode.VE
        data["title"] = VerdictCode.VE.label
        data["message"] = first_message_from_errordict(submit_form.errors)

    submission = Submission(
        code=code[:5000],
        verdict_code=data["verdict"],
        verdict_message=data["message"],
        user=request.user,
        problem=general_problem,
    )
    submission.save()

    # Look for obtained achievements
    achievement_list = check_if_get_achievement(request.user, data["verdict"])
    if achievement_list:
        context = {"achievement_list": achievement_list, "user": request.user.pk}
        html = render_to_string("achievement_notice.html", context)
        data["achievements"] = html
    logger.debug("Stored submission %s", submission)
    return JsonResponse(data)


@login_required
def password_change_done(request):
    """Password change confirmation"""
    return render(request, "password_change_done.html")


@login_required
def test_error_500(request):
    """Generates a server internal error, only for testing error reporting in deployment"""
    if request.user and request.user.is_staff:
        div = (5 + 5) - (5 * 2)
        return HttpResponse(8 / div)  # ZeroDivisionError, error 500
    return HttpResponseNotFound()


def cell_ranking(problem):
    """Generates the text inside a ranking cell"""
    cell_str = f"{problem['correct_submissions']}/{problem['total_submissions']}"
    if problem["correct_submissions"] > 0:
        cell_str += f" ({problem['first_correct_submission']})"
    return cell_str


_FORMULA_INJECTION_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def sanitize_spreadsheet_cell(value):
    """Neutralizes CSV/formula injection by prefixing values that a spreadsheet
    application could interpret as a formula with a leading apostrophe"""
    if isinstance(value, str) and value.startswith(_FORMULA_INJECTION_PREFIXES):
        return "'" + value
    return value


@staff_member_required
def download_ranking(request, collection_id):
    """Download ODS file with the ranking. Receives the following GET parameters:
    * group (number, required): group ID
    * start (date YYYY-MM-DD, required)
    * end (date YYYY-MM-DD, required)
    """
    collection = get_object_or_404(Collection, pk=collection_id)
    result_form = DownloadRankingForm(request.GET)
    if not result_form.is_valid():
        return HttpResponseNotFound(str(result_form.errors))  # Invalid parameters

    group = get_object_or_404(Group, pk=result_form.cleaned_data["group"])
    start = result_form.cleaned_data.get("start")
    end = result_form.cleaned_data.get("end")
    # Extends 'end' to 23:59:59 to cover today's latest submissions. Otherwise, ranking is not
    # updated until next day (as plain dates have time 00:00:00)
    end = datetime(end.year, end.month, end.day, 23, 59, 59).astimezone()
    start = datetime(start.year, start.month, start.day, 0, 0, 0).astimezone()

    sheet_rows = [
        # Sheet header: collection name, dates and group in first 4 rows
        [gettext("Colección"), sanitize_spreadsheet_cell(collection.name_md)],
        [gettext("Grupo"), sanitize_spreadsheet_cell(str(group))],
        [gettext("Desde"), str(start)],
        [gettext("Hasta"), str(end)],
        [],
        # Table header [Pos., User, Exercises..., Score, Solved] in row 6
        [gettext("Pos."), gettext("Usuario")]
        + [sanitize_spreadsheet_cell(problem.title_md) for problem in collection.problems()]
        + [gettext("Puntuación."), gettext("Resueltos")],
    ]

    # Ranking row by row
    for user in collection.ranking(start, end, group):
        sheet_rows.append(
            [user.pos, sanitize_spreadsheet_cell(user.username)]
            + [cell_ranking(problem) for _, problem in user.results.items()]
            + [user.score, user.num_solved]
        )
    # Saves ODS to memory and includes it in the response
    buffer = io.BytesIO()
    save_data(buffer, {str(group): sheet_rows})
    buffer.seek(0)  # Moves to the beginning of the buffer
    return FileResponse(buffer, as_attachment=True, filename="ranking.ods")


@staff_member_required
def statistics_submissions(request):
    """Shows statistics page containing charts and other summarized information. GET parameters:
      * group = Group ID (optional). If not set, students of all the groups and also those without group
      * start = date YYYY-MM-DD (optional). If not set, first day of the current course
      * end = date YYYY-MM-DD (optional). If not set, today
    """
    form = ResultStaffForm(request.GET)
    if not form.is_valid():
        # Error 404 with all the validation errors as HTML
        return HttpResponseNotFound(str(form.errors))
    group_id = form.cleaned_data["group"]
    group = None if group_id is None else get_object_or_404(Group, pk=group_id)
    start_date, end_date = period_or_current_course(form.cleaned_data["start"], form.cleaned_data["end"])
    submissions = student_submissions(group, start_date, end_date)

    # Only groups with active students
    groups = Group.objects.filter(user__is_staff=False, user__is_active=True).distinct().order_by("name")
    all_days = submissions_by_day(submissions=submissions)
    start = all_days[0][0] if all_days else None
    end = all_days[-1][0] if all_days else None
    # One series per verdict, all of them with the same days
    submissions_per_day = [
        {"name": code, "data": submissions_by_day(start, end, verdict_code=code, submissions=submissions)}
        for code in VerdictCode.values
    ]
    return render(
        request,
        "statistics_submissions.html",
        {
            "submissions_per_day": submissions_per_day,
            "submission_count": submission_count(submissions),
            "participating_users": participation_per_group(groups if group is None else [group], submissions),
            "problems": submissions_per_problem(submissions),
            "collections": Collection.objects.all().order_by("position", "-creation_date"),
            "verdicts": [verdict.value for verdict in TABLE_VERDICTS],
            "groups": groups,
            "current_group": group,
            "start_date": start_date,
            "end_date": end_date,
        },
    )


@staff_member_required
def statistics_executor(request, name):
    """Fragment of HTML with the status of an executor. The statistics page loads it separately because checking
    the executors can be slow"""
    if name not in CHECKS:
        return HttpResponseNotFound()
    return render(request, "executor_status.html", {"status": executor_status(name)})


@login_required
@require_POST
def get_hint(request, problem_id):
    """Hint request, returns a JSON with the information of the next hint"""
    problem = get_object_or_404(Problem, pk=problem_id)
    num_subs = Submission.objects.filter(problem=problem, user=request.user).count()
    list_hints = Hint.objects.filter(problem=problem).order_by("num_submit")
    list_used_hints = UsedHint.objects.filter(user=request.user.pk).filter(hint_definition__problem=problem)
    data = {"hint": "", "msg": "", "more_hints": False}
    num_hint = list_used_hints.count()

    # if there are not more hints available
    if list_hints.count() == list_used_hints.count():
        data["more_hints"] = False
        data["msg"] = _("No hay más pistas disponibles para este ejercicio.")
    else:
        hint = list_hints[num_hint]

        # if the number of wrong submission is less than the number of submissions
        if num_subs >= hint.num_submit:
            hint_number = list_used_hints.count() + 1
            context = {"hint_number": hint_number, "text": hint.get_text_html()}
            html = render_to_string("hint.html", context)
            data["hint"] = html
            used_hint = UsedHint(user=request.user, hint_definition=hint)
            used_hint.save()
            if list_hints.count() == list_used_hints.count():
                data["more_hints"] = False
                data["msg"] = _("No hay más pistas disponibles para este ejercicio.")
            else:
                data["more_hints"] = True
        else:
            num = hint.num_submit - num_subs
            data["more_hints"] = True
            data["msg"] = ngettext(
                "Te falta %(num)d envío para desbloquear la siguiente pista",
                "Te faltan %(num)d envíos para desbloquear la siguiente pista",
                num,
            ) % {"num": num}

    return JsonResponse(data)
