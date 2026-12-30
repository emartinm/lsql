"""
Copyright Enrique Martín <emartinm@ucm.es> 2021

Class to connect to DES (Datalog Educational System, http://des.sourceforge.net/) in order to detect
more errors and warnings in SELECT queries and DML problems

Need the environment variable DES_BIN pointing to DES binary
"""

import os
import subprocess  # nosec B404
import time

import lsql.settings
import sqlglot
from django.core.mail import mail_admins
from logzero import logger, setup_logger

from .exceptions import DESException
from .oracle_driver import clean_sql
from .types import DesMessageType

UNRECOGNIZED_LOGGER = setup_logger(
    name="DES_logger_unrecognized",
    logfile=f"{lsql.settings.BASE_DIR}/../log/des_logger_unrecognized.log",
)
UNABLE_OUTPUT_LOGGER = setup_logger(
    name="DES_logger_unable_output",
    logfile=f"{lsql.settings.BASE_DIR}/../log/des_logger_unable_output.log",
)


def get_block(output, pos, sep):
    """Returns the current block of output from 'pos' to the next separator in the list of 'sep'.
    Also returns the position where there the first separator of the list 'sep' is
    """
    sep_pos = []
    for separator in sep:
        sep_pos.append(output.find(separator, pos))
    first_separator = min(s for s in sep_pos if s >= 0)  # Position of the first separator found (discarding -1)
    current_block = output[pos:first_separator]
    return current_block, first_separator


def parse_tapi_error_messages(output, pos):
    """Returns the list of DES error messages (Type, Message) until the next '$eot', starting from pos"""
    msgs = []
    current_msg, pos = get_block(output, pos, ["\n"])
    pos += 1
    while current_msg != "$eot":
        error_number, pos = get_block(output, pos, ["\n"])
        pos += 1
        error_type = DesMessageType(int(error_number))
        content, pos = get_block(output, pos, ["\n$error\n", "\n$eot\n", "\n$\n"])
        if output[pos : pos + 3] == "\n$\n":
            pos += 3
            snippet, pos = get_block(output, pos, ["$error", "$eot"])
        else:
            snippet = None
            pos += 1
        msgs.append((error_type, content, snippet))
        current_msg, pos = get_block(output, pos, ["\n"])
        pos += 1
    return msgs


def parse_tapi_cmd(output: str, pos: int) -> tuple:
    """Parses the output of a DES TAPI command starting from position 'pos'.
    Returns a tuple containing the position *after* the command output and also the list of messages
    related to the TAPI command (which can be empty if the execution was successful).
    """
    try:
        end_line = output.find("\n", pos)
        cmd_result = output[pos:end_line].strip()
        if cmd_result == "$success":
            # For DDL statements: CREATE TABLE, DROP TABLE
            return end_line + 1, []
        if cmd_result == "$eot":
            # For /parse and /mparse and SQL queries that are correct
            return end_line + 1, []
        if cmd_result.isdigit():
            # For INSERT, DELETE, UPDATE statements that affects some rows
            return end_line + 1, []
        if cmd_result == "$error":
            # Output containing one or several messages (error, warning or info)
            end_output = output.find("$eot", pos)
            end_eot = output.find("\n", end_output) + 1
            msgs = parse_tapi_error_messages(output, pos)
            return end_eot, msgs
    except Exception as excp:
        # Any Exception will be translated into raise a DESException exception
        raise DESException(f"Unable to parse TAPI output <<{output[pos:]}>>") from excp

    raise DESException(f"Case not expected when parsing DES output: <{cmd_result}>")


def parse_tapi_commands(output: str, num_commands: int, pos: int) -> list:
    """Parses the output of several DES TAPI commands whose output start from position 'pos'.
    Returns a list of lists, with the messages for each TAPI command.
    """
    msg_list = []
    for _ in range(num_commands):
        pos, msgs = parse_tapi_cmd(output, pos)
        msg_list.append(msgs)
    return msg_list


def execute_des_script(script):
    """Runs DES with 'script' as input, and returns the standard output.
    Raises DESException if timeouts or other execution error"""
    des_timeout = int(os.environ.get("DES_TIMEOUT", 10))  # in seconds, default 10s
    init = time.time()
    try:
        # Not in text mode, because it would replace by new lines the '\r' that DES uses to clean its progress messages
        output = subprocess.check_output(  # nosec B603
            os.environ["DES_BIN"], input=script.encode("utf8"), timeout=des_timeout
        ).decode("utf8")
        logger.debug("DES execution time (seconds): %s", time.time() - init)
        # Removes the banner and the output of the initial configuration statements, i.e., those in des.cnf
        return output[output.find("DES-SQL> $") + len("DES-SQL> ") :]
    except subprocess.TimeoutExpired as error:
        raise DESException(
            f"Timeout when invoking DES. Timeout: {error.timeout}. Execution time (seconds): {time.time() - init}"
        ) from error
    except subprocess.CalledProcessError as error:  # pragma: no cover
        # Any severe error when invoking DES
        raise DESException(
            f"Error when invoking DES. Status code: {error.returncode}. "
            f"Execution time (seconds): {time.time() - init}"
        ) from error


def filter_unrecognized_start_of_input(msgs, create, insert, code):
    """Replaces DES error messages 'Unrecognized start of input' with empty messages, as they
    indicate that DES couldn't handle the SQL and do not provide any information to the user.
    If some message of this type is found, sends an email to admin
    """
    filtered_msgs = []
    unrecognized_input_found = False
    for msg_group in msgs:
        inner_msgs = []
        for error_type, error_text, snippet in msg_group:
            if error_type == DesMessageType.ERROR and error_text == "Unrecognized start of input.":
                unrecognized_input_found = True
            else:
                inner_msgs.append((error_type, error_text, snippet))
        filtered_msgs.append(inner_msgs)

    if unrecognized_input_found:
        UNRECOGNIZED_LOGGER.debug(
            'DES error "Unrecognized start of input" found in\n\n%s\n\n%s\n\n%s\n------------',
            create,
            insert,
            code,
        )
        send_des_unrecognize_input_email(create, insert, code)
    return filtered_msgs


def discard_errors(stmt_msgs):
    """Given pairs (statement, DES messages), removes the messages of type ERROR and also the INFO messages of
    those statements with errors, as they only complement the error. WARNING messages are always kept.
    Useful when Oracle accepts the code: DES errors are then due to unsupported syntax or to the case of names
    """
    filtered = []
    for stmt, msgs in stmt_msgs:
        if any(msg_type == DesMessageType.ERROR for msg_type, _, _ in msgs):
            msgs = [msg for msg in msgs if msg[0] == DesMessageType.WARNING]
        filtered.append((stmt, msgs))
    return filtered


def send_des_unrecognize_input_email(create: str, insert: str, code: str) -> None:
    """Sends an e-mail to admins with the information of the 'Unrecognized start of input' DES error"""
    subject = 'DES error "Unrecognized start of input"'
    body = f"""Code to reproduce the error
----------------------------
{create}

{insert}

{code}
----------------------------
"""
    mail_admins(subject, body, fail_silently=True)


class DesExecutor:
    """Class to connect to DES using the TAPI interface"""

    __DES = None  # Singleton object for DesExecutor

    @classmethod
    def get(cls):
        """Singleton DB"""
        if cls.__DES is None:
            cls.__DES = DesExecutor()
        return cls.__DES

    @classmethod
    def is_safe_for_des(cls, sql, dialect="oracle"):
        try:
            sqlglot.parse(sql, dialect=dialect)
        except sqlglot.errors.ParseError:
            return False
        return True

    def get_des_messages_select(self, create, insert, query):
        """Invokes DES to obtain all the messages related to the query (error, warning and info).
        Returns a list of pairs (statement, [(msg_type, text, query_fragment)]), or throws a DESException
        if there is some error when executing DES (or timeouts)
        """
        return self._get_des_messages(create, insert, query, is_dml=False)

    def get_des_messages_dml(self, create, insert, dml):
        """The same as get_des_messages_select for DML statements"""
        return self._get_des_messages(create, insert, dml, is_dml=True)

    def _get_des_messages(self, create, insert, code, is_dml):
        """Invokes DES with every statement of create and insert, and then with the DML statements or the query"""
        try:
            if not all(self.is_safe_for_des(sql) for sql in (create, insert, code)):
                UNABLE_OUTPUT_LOGGER.error(
                    "Unsafe code in SQL for DES: \n------\n\n%s\n\n%s\n\n%s\n------", create, insert, code
                )
                return []

            statements = clean_sql(create) + clean_sql(insert) + (clean_sql(code) if is_dml else [])
            script = "".join(f"/tapi {stmt.replace('\n', ' ').strip()}\n" for stmt in statements)
            if not is_dml:
                statements.append(code)
                script += f"/tapi /mparse\n{code}\n$eot\n"

            msgs = parse_tapi_commands(execute_des_script(script), len(statements), pos=0)
            # Remove and log DES errors <Unrecognized start of input>
            msgs = filter_unrecognized_start_of_input(msgs, create, insert, code)
            return list(zip(statements, msgs, strict=True))
        except Exception as excp:
            # If DES output cannot be obtained, log with detail (to avoid failing the submission, catches all)
            UNABLE_OUTPUT_LOGGER.error(
                "Unable to obtain DES output: %s\n------\n\n%s\n\n%s\n\n%s\n------", excp, create, insert, code
            )
            raise DESException(excp) from excp
