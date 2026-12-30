"""
Copyright Enrique Martín <emartinm@ucm.es> 2021

Methods for obtaining statistical information about submissions
"""

from collections import Counter, defaultdict
from datetime import UTC, datetime, time
from statistics import mean, median, quantiles, stdev

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db.models import Count
from django.utils import timezone

from .models import Problem, Submission
from .types import VerdictCode

# Order of the verdicts in the tables, the most common ones first
TABLE_VERDICTS = [
    VerdictCode.AC,
    VerdictCode.WA,
    VerdictCode.RE,
    VerdictCode.TLE,
    VerdictCode.VE,
    VerdictCode.IE,
]


def day_to_epoch(date):
    """Epoch in milliseconds of the day of 'date' in the time zone of the judge, at 00:00 UTC because charts use UTC"""
    day = timezone.localtime(date).date()
    return int(datetime.combine(day, time(), tzinfo=UTC).timestamp()) * 1000


def student_submissions(group=None, start=None, end=None):
    """Submissions of the active students (ignores staff and inactive users), optionally only those of the students
    of a group and those sent in the range of datetimes [start, end]"""
    students = get_user_model().objects.filter(is_staff=False, is_active=True)
    if group is not None:
        students = students.filter(groups=group)
    submissions = Submission.objects.filter(user__in=students)
    if start is not None:
        submissions = submissions.filter(creation_date__gte=start)
    if end is not None:
        submissions = submissions.filter(creation_date__lte=end)
    return submissions


def submissions_by_day(start=None, end=None, verdict_code=None, submissions=None):
    """Returns a list [[epoch in milliseconds, count of submissions]] summing the number of submissions of some
    verdict in the range of days [start, end] expressed as epoch in milliseconds. *Used for drawing charts*
    If verdict_code is None, it counts all the submissions independently of the verdict code.
    If start is None, begins with the first submission os that verdict. If end is None, finishes with the last
    submission of that verdict. Returns an element [[epoch, 0]] for those days without submissions of that
    verdict. Considers only 'submissions', by default all the submissions by active students.
    """
    if submissions is None:
        submissions = student_submissions()
    codes = VerdictCode.values if verdict_code is None else [verdict_code]
    subs = submissions.filter(verdict_code__in=codes).order_by("pk")

    # Day of every submission
    days = [day_to_epoch(date) for date in subs.values_list("creation_date", flat=True)]
    if not days and (start is None or end is None):
        # No submissions to obtain the range of days
        return []

    first = min(days) if start is None else start
    last = max(days) if end is None else end
    counter = Counter(days)
    # counter[day] returns 0 if 'day' does not appear in the counter
    return [[day, counter[day]] for day in range(first, last + 1, 24 * 60 * 60 * 1000)]


def submission_count(submissions=None):
    """Counts the number of submission grouped by verdict_code and also the total. Considers only 'submissions',
    by default all the submissions by active students. Return a dictionary {verdict_code: int, 'all': int}
    considering all the verdict codes defined, even if they are not related to any submission (value of 0)
    """
    if submissions is None:
        submissions = student_submissions()
    counter = submissions.values("verdict_code").annotate(count=Count("verdict_code"))
    result = {k: 0 for k in VerdictCode.values}
    counts = {entry["verdict_code"]: entry["count"] for entry in counter}
    result.update(counts)  # Keep all verdict_codes, even those withouth submissions (value of 0)
    result["all"] = sum(result.values())
    return result


def participation_per_group(groups=None, submissions=None):
    """Returns a dictionary with information for each group in 'groups' (by default, all of them) considering only
    'submissions' (by default, all the submissions by active students)
    {
        group: {
            'participating': int,  # number of participating users
            'acc': int,            # no. users with at least one AC submission
            'all': int             # total no. users
            'total': int           # total number of submissions,
            'avg': float           # avg. submission per participating user
            'stdev': float         # stdev of submissions per participating user
            'quantiles': float     # cut points 0%-25%-50%-75%-100% of submissions per participating user
        }
    }
    Users are considered "participating" if they have sent one submission, and only non-staff and active users
    are counted.
    """
    if groups is None:
        groups = Group.objects.all()
    if submissions is None:
        submissions = student_submissions()
    participating = {}
    for group in groups:
        users = group.user_set.filter(is_staff=False, is_active=True)
        if len(users) == 0:
            # Do not compute statistics for groups without students (non-staff active accounts)
            continue
        participating_count = submissions.filter(user__in=users).order_by("user").distinct("user").count()
        acc_count = (
            submissions.filter(verdict_code=VerdictCode.AC, user__in=users)
            .order_by("user")
            .distinct("user")
            .count()
        )
        # Statistics of submissions per user
        subs_per_user = submissions.filter(user__in=users).values("user").annotate(count=Count("user"))
        list_num_subs = [entry["count"] for entry in subs_per_user]
        participating[group.name] = {
            "participating": participating_count,
            "all": users.count(),
            "total": sum(list_num_subs),
            "acc": acc_count,
            "avg": mean(list_num_subs) if list_num_subs else float("nan"),
            "stdev": stdev(list_num_subs) if len(list_num_subs) >= 2 else float("nan"),
            "quantiles": " - ".join(
                map(
                    str,
                    [min(list_num_subs)] + quantiles(list_num_subs, n=4, method="inclusive") + [max(list_num_subs)],
                )
            )
            if len(list_num_subs) >= 5
            else "N/A",
        }
    return participating


def submissions_per_problem(submissions):
    """Returns a list with a dictionary for each problem, even those without submissions, sorted by decreasing number
    of submissions:
    {
        'problem': Problem,
        'position': int,        # position of the problem when sorted by collection
        'tried': int,           # no. users with at least one submission
        'solved': int,          # no. users with at least one AC submission
        'solved_percent': int,  # percentage of the users that tried the problem, None if there are no users
        'total': int,           # no. submissions
        'verdicts': [int],      # no. submissions with each verdict, in the order of TABLE_VERDICTS
        'attempts': float       # median of the submissions needed for the first AC, None if nobody solved it
    }
    """
    verdicts = defaultdict(Counter)  # {problem: {verdict: no. submissions}}
    sent = defaultdict(Counter)  # {problem: {user: no. submissions}}
    attempts = defaultdict(dict)  # {problem: {user: no. submissions until the first AC}}
    for problem, user, verdict in submissions.order_by("pk").values_list("problem", "user", "verdict_code"):
        verdicts[problem][verdict] += 1
        sent[problem][user] += 1
        if verdict == VerdictCode.AC:
            attempts[problem].setdefault(user, sent[problem][user])

    problems = (
        Problem.objects.select_related("collection")
        .only("title_html", "collection__name_html")
        .order_by("collection__position", "-collection__creation_date", "collection", "position", "creation_date")
    )
    result = []
    for position, problem in enumerate(problems):
        tried, solved = len(sent[problem.pk]), len(attempts[problem.pk])
        result.append(
            {
                "problem": problem,
                "position": position,
                "tried": tried,
                "solved": solved,
                "solved_percent": round(100 * solved / tried) if tried else None,
                "total": sum(verdicts[problem.pk].values()),
                "verdicts": [verdicts[problem.pk][code] for code in TABLE_VERDICTS],
                "attempts": median(attempts[problem.pk].values()) if solved else None,
            }
        )
    return sorted(result, key=lambda info: -info["total"])
