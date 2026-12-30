"""
Copyright Enrique Martín <emartinm@ucm.es> 2020

Parse problem and set of collections from a ZIP file.
Uses utf-8-sig as encoding for reading files inside ZIPs because Windows editors can insert a BOM
"""

import json
from zipfile import ZipFile

from django.conf import settings

from .exceptions import ZipFileParsingException
from .types import ProblemType

__JSON_NAME = "problem.json"
# Files that every ZIP must contain, and attribute of the problem that stores their content
__COMMON_FILES = {"text.md": "text_md", "create.sql": "create_sql", "insert.sql": "insert_sql"}
# Additional files of each type of problem
__TYPE_FILES = {
    ProblemType.SELECT: {"solution.sql": "solution"},
    ProblemType.DML: {"solution.sql": "solution"},
    ProblemType.FUNCTION: {"solution.sql": "solution", "tests.sql": "calls"},
    ProblemType.PROC: {"solution.sql": "solution", "tests.sql": "proc_call"},
    ProblemType.TRIGGER: {"solution.sql": "solution", "tests.sql": "tests"},
    ProblemType.DISC: {"incorrect_query.sql": "incorrect_query", "correct_query.sql": "correct_query"},
}


def extract_json(file, problem_type):
    """
    :param problem_type: Problem type that should appear in the JSON file
    :param file: ZIP file
    :return: dict with the JSON file inside the ZIP
    """
    with ZipFile(file) as zfile:
        if __JSON_NAME not in zfile.namelist():
            raise ZipFileParsingException(f"Missing file {__JSON_NAME}")

        with zfile.open(__JSON_NAME, "r") as jsonfile:
            try:
                problem_json = json.load(jsonfile)
            except json.decoder.JSONDecodeError as excp:
                raise ZipFileParsingException(f"Error when opening {__JSON_NAME}: {excp}") from excp

        json_problem_type = problem_json.get("type", None)
        if problem_type is not None and json_problem_type is None:
            raise ZipFileParsingException(f'Missing field "type" in file {__JSON_NAME}')
        if problem_type is not None and json_problem_type != problem_type:
            raise ZipFileParsingException(
                f'Invalid "type" field in {__JSON_NAME}: expected {problem_type} but {json_problem_type} obtained'
            )
    return problem_json


def get_problem_type_from_zip(file):
    """Returns the problem type of a ZIP file, or None if not defined in the JSON file"""
    problem_json = extract_json(file, None)
    type_str = problem_json.get("type", None)
    if type_str is None:
        return None
    try:
        problem_type = ProblemType(problem_json.get("type", None))
        return problem_type
    except ValueError as excp:
        raise ZipFileParsingException(f"Problem type is not defined in {file}") from excp


def get_language_from_json(problem_json):
    """Extracts the language code from problem JSON. If not defined, returns default language"""
    lang = problem_json.get("language", settings.LANGUAGE_CODE)
    if lang not in map(lambda x: x[0], settings.LANGUAGES):
        raise ZipFileParsingException(f"Unsupported language in {__JSON_NAME}: {lang}")
    return lang


def extract_hints_from_file(problem, zfile):
    """Extracts the hints from the file hints.md"""
    hint_separation = "@@@new hint@@@"
    hints = []
    with zfile.open("hints.md", "r") as hints_file:
        hints_str = hints_file.read().decode(encoding="utf-8-sig")

    hints_list = hints_str.split(hint_separation)
    for hint in hints_list:
        hint_tuple_list = hint.lstrip().split(sep="\n", maxsplit=1)

        try:
            n_sub = int(hint_tuple_list[0])
        except Exception as excp:
            raise ZipFileParsingException("Invalid value for number of submissions, must be a number") from excp

        if n_sub < 0:
            raise ZipFileParsingException(f"Invalid value for number of submissions: {n_sub} in hints.md")

        description = hint_tuple_list[1].strip()
        if len(description) == 0:
            raise ZipFileParsingException("Hint description cannot be empty in hints.md")

        hints.append((n_sub, description))

    problem.hints_info = hints


def valid_num_statements(problem):
    """Whether the range of statements is valid for the type of problem"""
    if problem.problem_type() == ProblemType.SELECT:
        return problem.min_stmt == problem.max_stmt == 1
    if problem.problem_type() in (ProblemType.DML, ProblemType.DISC):
        return 0 < problem.min_stmt <= problem.max_stmt
    return True  # The number of statements is not used


def load_problem(problem, file):
    """
    Load the problem information from a ZIP file and updates the attributes of 'problem'
    :param problem: Problem of any type to update
    :param file: ZipFile previously opened and with a JSON File
    :return: None or raise ZipFileParsingException if there is any problem
    """
    state = "Checking file existence"
    try:
        problem_type = problem.problem_type()
        problem_json = extract_json(file, problem_type)
        with ZipFile(file) as zfile:
            files = __COMMON_FILES | __TYPE_FILES[problem_type]
            if not files.keys() <= set(zfile.namelist()):
                raise ZipFileParsingException(f"ZIP file must contain the following files: {[__JSON_NAME, *files]}")

            if problem_type == ProblemType.DISC:
                problem.solution = ""  # Optional file
                if "solution.sql" in zfile.namelist():
                    files["solution.sql"] = "solution"

            state = "Reading JSON file"
            problem.title_md = problem_json.get("title", "")
            problem.language = get_language_from_json(problem_json)
            problem.min_stmt = int(problem_json.get("min_stmt", "1"))
            problem.max_stmt = int(problem_json.get("max_stmt", "1"))
            problem.position = int(problem_json["position"])
            if problem_type in (ProblemType.SELECT, ProblemType.DISC):
                problem.check_order = bool(problem_json.get("check_order"))  # None will be converted to False
            if not problem.title_md or not valid_num_statements(problem):
                raise ZipFileParsingException('Invalid value in JSON file: "title", "min_stmt" or "max_stmt"')

            for filename, attribute in files.items():
                state = f"Reading {filename} file"
                content = zfile.read(filename).decode(encoding="utf-8-sig")
                setattr(problem, attribute, content.strip() if filename == "tests.sql" else content)

            if "hints.md" in zfile.namelist():
                state = "Reading hints.md file"
                extract_hints_from_file(problem, zfile)
    except ZipFileParsingException:
        raise
    except Exception as excp:
        raise ZipFileParsingException(f"{state}: {type(excp)} - {excp}") from excp
