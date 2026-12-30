"""
Copyright Enrique Martín <emartinm@ucm.es> 2020
Functions that process HTTP connections
"""

import io
from datetime import datetime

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
    return Problem.objects.filter(pk=problem_id).select_subclasses().first()


def visible_collections(user):
    """Collections that the user can see: all of them for teachers, and only the visible ones for students"""
    collections = Collection.objects.order_by("position", "-creation_date")
    return collections if user.is_staff else collections.filter(visible=True)


def sql_file(content, filename):
    """Response that downloads a SQL script"""
    return HttpResponse(
        content,
        content_type="application/sql",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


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
    if verdict == VerdictCode.AC:
        definitions = AchievementDefinition.objects.all().select_subclasses()
    else:
        # The only achievement that does not need a correct submission
        definitions = NumSubmissionsProblemsAchievementDefinition.objects.all()
    return [definition for definition in definitions if definition.check_and_save(user)]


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
    form = ResultStaffForm(request.GET) if request.user.is_staff else ResultStudentForm(request.GET)
    if not form.is_valid():
        # Error 404 with all the validation errors as HTML
        return HttpResponseNotFound(str(form.errors))
    group_id = form.cleaned_data["group"]

    # Show only groups with students
    groups = Group.objects.all() if request.user.is_staff else request.user.groups.all()
    groups_with_students = Group.objects.filter(user__is_staff=False)
    available_groups = groups.filter(pk__in=groups_with_students).order_by("name")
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

    # Students cannot choose the dates
    start, end = period_or_current_course(form.cleaned_data.get("start"), form.cleaned_data.get("end"))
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
    return render(request, "result.html", {"results": visible_collections(request.user)})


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
    group = None if group_id is None else get_object_or_404(Group, pk=group_id)
    authors = get_user_model().objects.filter(is_staff=True)
    if group is not None:
        authors = authors.filter(groups=group)
    cols = visible_collections(request.user).filter(author__in=authors)
    for collection in cols:
        # Templates can only invoke nullary functions or access object attribute, so we store
        # the number of problems solved by the user in an attribute
        collection.num_solved = collection.num_solved_by_user(request.user)

    return render(
        request,
        "collections.html",
        {
            "collections": cols,
            "filter_groups": Group.objects.filter(user__is_staff=True).distinct().order_by("name"),
            "group_name": "" if group is None else group.name,
        },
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
    if not form.is_valid():
        return HttpResponseNotFound(str(form.errors))
    problem_id, user_id = form.cleaned_data["problem_id"], form.cleaned_data["user_id"]
    start, end = form.cleaned_data["start"], form.cleaned_data["end"]
    problem = None if problem_id is None else get_object_or_404(Problem, pk=problem_id)
    user = request.user if user_id is None else get_object_or_404(get_user_model(), id=user_id)
    if not request.user.is_staff and user != request.user:
        return HttpResponseForbidden("Forbidden")

    submissions = Submission.objects.filter(user=user).order_by("-pk")
    if problem is not None:
        submissions = submissions.filter(problem=problem)
    if start is not None:
        submissions = submissions.filter(creation_date__date__gte=start)
    if end is not None:
        submissions = submissions.filter(creation_date__date__lte=end)
    return render(request, "submissions.html", {"submissions": submissions, "user": user})


@login_required
def show_achievements(request, user_id):
    """Achievements page"""
    user = get_object_or_404(get_user_model(), id=user_id)  # 404 if user doesn't exist
    unlocked = ObtainedAchievement.objects.filter(user=user)
    locked = AchievementDefinition.objects.exclude(pk__in=unlocked.values("achievement_definition")).order_by("pk")
    return render(
        request,
        "achievements.html",
        {"locked": locked, "unlocked": unlocked, "username": user.username},
    )


@login_required
def show_hints(request):
    """Used hints page"""
    hints = {}  # {problem pk: [UsedHint]}
    for hint in UsedHint.objects.filter(user=request.user).order_by("request_date").select_related("hint_definition"):
        hints.setdefault(hint.hint_definition.problem_id, []).append(hint)
    return render(request, "hints.html", {"hints": hints})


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
    return sql_file(submission.code, "code.sql")


@login_required
def download(_, problem_id):
    """Returns a script with the SQL code for creation and insertion"""
    problem = get_object_or_404(Problem, pk=problem_id)
    return sql_file(problem.create_sql + "\n\n" + problem.insert_sql_list()[0], "create_insert.sql")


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


def judge_submission(problem, code):
    """Judges the code and returns a dictionary with the verdict and its message, the feedback of Oracle and DES, and
    the position of the error if it is known"""
    data = {"verdict": VerdictCode.IE, "feedback": "", "des": ""}
    try:
        data["verdict"], data["feedback"] = problem.judge(code, OracleExecutor.get())  # AC or WA
        extend_dictionary_with_des(data, problem, code, ignore_errors=True)  # Check DES if needed
    except ExecutorException as excp:
        if excp.error_code == OracleStatusCode.EXECUTE_USER_CODE:
            data["verdict"] = VerdictCode.RE
            data["feedback"] = (
                f"{excp.statement} --> {excp.message}"
                if problem.problem_type() == ProblemType.FUNCTION
                else excp.message
            )
            data["position"] = excp.position
            data["position_msg"] = _("Posición: línea {row}, columna {col}").format(
                row=excp.position[0] + 1, col=excp.position[1] + 1
            )
            extend_dictionary_with_des(data, problem, code)
        elif excp.error_code == OracleStatusCode.TLE_USER_CODE:
            data["verdict"] = VerdictCode.TLE
            extend_dictionary_with_des(data, problem, code, ignore_errors=True)
        elif excp.error_code == OracleStatusCode.NUMBER_STATEMENTS:
            data["verdict"] = VerdictCode.VE
        elif excp.error_code == OracleStatusCode.COMPILATION_ERROR:
            data["verdict"] = VerdictCode.WA
            data["feedback"] = compile_error_to_html_table(excp.message)
    data["message"] = data["verdict"].message(problem)
    return data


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
    code = ""
    if submit_form.is_valid():
        code = submit_form.cleaned_data["code"]
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_try_advisory_lock(%s)", [request.user.pk])
            (lock_acquired,) = cursor.fetchone()
        if not lock_acquired:
            # Another submission from this user is still being judged: reject instead of
            # piling another sandboxed Oracle user onto the shared admin-connection pool
            return HttpResponse(status=429)
        try:
            logger.debug("Checking submission to problem PK=%s. Code: %s", problem_id, code)
            data = judge_submission(problem, code)
        finally:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_unlock(%s)", [request.user.pk])
    else:
        message = first_message_from_errordict(submit_form.errors)
        data = {"verdict": VerdictCode.VE, "message": message, "feedback": "", "des": ""}
    data["title"] = data["verdict"].label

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
    start, end = period_or_current_course(result_form.cleaned_data["start"], result_form.cleaned_data["end"])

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
    hints = Hint.objects.filter(problem=problem).order_by("num_submit")
    num_hints = hints.count()
    num_used = UsedHint.objects.filter(user=request.user, hint_definition__problem=problem).count()
    data = {"hint": "", "msg": "", "more_hints": True}

    if num_used < num_hints:
        hint = hints[num_used]
        missing = hint.num_submit - Submission.objects.filter(problem=problem, user=request.user).count()
        if missing > 0:
            data["msg"] = ngettext(
                "Te falta %(num)d envío para desbloquear la siguiente pista",
                "Te faltan %(num)d envíos para desbloquear la siguiente pista",
                missing,
            ) % {"num": missing}
        else:
            UsedHint.objects.create(user=request.user, hint_definition=hint)
            num_used += 1
            data["hint"] = render_to_string("hint.html", {"hint_number": num_used, "text": hint.get_text_html()})

    if num_used == num_hints:
        data["more_hints"] = False
        data["msg"] = _("No hay más pistas disponibles para este ejercicio.")
    return JsonResponse(data)
