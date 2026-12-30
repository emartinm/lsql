"""
Copyright Enrique Martín <emartinm@ucm.es> 2020

Class to connect to Oracle and execute the different types of problems
"""

# Uses oracledb in "thin mode": it connects to Oracle Database 12.1 or later without the Oracle Client libraries.
# In "thick mode" the creation of the pool hung forever in production, inside those libraries

import json
import os
import re
import secrets
import threading
from contextlib import contextmanager

import oracledb
import sqlparse
from django.core.serializers.json import DjangoJSONEncoder
from logzero import logger

from .exceptions import ExecutorException
from .types import OracleStatusCode

typenames_map = {
    # Based on https://python-oracledb.readthedocs.io/en/latest/user_guide/appendix_a.html
    #          https://python-oracledb.readthedocs.io/en/latest/api_manual/module.html#dbtypes
    oracledb.DB_TYPE_BFILE: "BFILE",
    oracledb.DB_TYPE_BINARY_DOUBLE: "DOUBLE",
    oracledb.DB_TYPE_BINARY_FLOAT: "FLOAT",
    oracledb.DB_TYPE_BINARY_INTEGER: "INTEGER",
    oracledb.DB_TYPE_BLOB: "BLOB",
    oracledb.DB_TYPE_BOOLEAN: "BOOLEAN",
    oracledb.DB_TYPE_CHAR: "CHAR",
    oracledb.DB_TYPE_CLOB: "CLOB",
    oracledb.DB_TYPE_CURSOR: "CURSOR",
    oracledb.DB_TYPE_DATE: "DATE",
    oracledb.DB_TYPE_INTERVAL_DS: "INTERVAL DAY TO SECOND",
    oracledb.DB_TYPE_INTERVAL_YM: "INTERVAL YEAR TO MONTH",
    oracledb.DB_TYPE_JSON: "JSON",
    oracledb.DB_TYPE_LONG: "LONG",
    oracledb.DB_TYPE_LONG_RAW: "LONG RAW",
    oracledb.DB_TYPE_LONG_NVARCHAR: "STRING",  # not a database type
    oracledb.DB_TYPE_NCHAR: "NCHAR",
    oracledb.DB_TYPE_NCLOB: "NCLOB",
    oracledb.DB_TYPE_NUMBER: "NUMBER",
    oracledb.DB_TYPE_NVARCHAR: "NVARCHAR",
    oracledb.DB_TYPE_OBJECT: "OBJECT",
    oracledb.DB_TYPE_RAW: "RAW",
    oracledb.DB_TYPE_ROWID: "ROWID",
    oracledb.DB_TYPE_TIMESTAMP: "TIMESTAMP",
    oracledb.DB_TYPE_TIMESTAMP_LTZ: "TIMESTAMP WITH LOCAL TIME ZONE",
    oracledb.DB_TYPE_TIMESTAMP_TZ: "TIMESTAMP WITH TIME ZONE",
    oracledb.DB_TYPE_UNKNOWN: "UNKNOWN",
    oracledb.DB_TYPE_UROWID: "UROWID",
    oracledb.DB_TYPE_VARCHAR: "VARCHAR",
    oracledb.DB_TYPE_XMLTYPE: "XMLTYPE",
}


def create_insert_all(statements: str) -> str | None:
    """Given 0 or more "INSERT INTO" statements, returns one "INSERT ALL" to insert all the
    rows in a single statement. One "INSERT ALL" requires about 1/6 of the time of a sequence
    of individual "INSERT INTO". *INSERT ALL statement is only valid in Oracle*

    If no INSERT appears in statements returns None

    Example:

    INSERT INTO t VALUES (1,2);
    INSERT INTO t2(id, age) VALUES (3,4);
        ==>
    INSERT ALL
        INTO t VALUES(1, 2)
        INTO t2(id, age) VALUES(3, 4)
    SELECT 1 FROM DUAL;
    """
    stmts = sqlparse.parse(sqlparse.format(statements, strip_comments=True))  # Removes comments before parsing
    if not stmts:
        return None
    insert_all = "INSERT ALL\n"
    for stmt in stmts:
        if stmt.get_type() != "INSERT":
            raise ValueError(f"Invalid INSERT statement: {stmt}")
        parts = ["    INTO"] + [fragment.value for fragment in stmt.get_sublists()] + ["\n"]
        insert_code = " ".join(parts)
        insert_all += insert_code
    insert_all += "SELECT 1 FROM DUAL\n"  # statements sent to cx_Oracle cannot have ending ';'
    return insert_all


def execute_insert_all(insert: str, conn):
    """From a sequence of 0 or more INSERT statements, translates them into INSERT ALL and
    executes the generated statement"""
    insert_all = create_insert_all(insert)
    if insert_all is not None:
        with conn.cursor() as cursor:
            cursor.execute(insert_all)


def replace_rest_stmt_blanks(statements):
    """Given a list[str] of SQL statements extends every statement with as many spaces and newlines as the previous
    and next statements. This way, executing each statement separately will produce the error in the same offset
    position as the complete SQL block, so they could be shown correctly in the editor. For example:

        'SELECT *\nFROM CLUB;\nSELECT *\nFROM CLUB;'          --> (Origina block code)
       ['SELECT *\nFROM CLUB;', '\nSELECT *\nFROM CLUB;']     --> (Split statements)
       ['SELECT *\nFROM CLUB;\n        \n          ',         --> (Split statements with equal length and \n)
        '        \n          \nSELECT *\nFROM CLUB;'
    """
    num_stmt = len(statements)
    result = []
    for i in range(num_stmt):
        pre = re.sub(r"\S", " ", "".join(statements[:i]))
        post = re.sub(r"\S", " ", "".join(statements[i + 1 :]))
        result.append(pre + statements[i] + post)
    return result


def clean_sql(code: str, min_stmt: int = None, max_stmt: int = None):
    """
    Parses SQL code into statements (removing comments and ';').
    :param code: str containing SQL code
    :param min_stmt: minimum number of statements
    :param max_stmt: maximum number of statements
    :return: [str] if code is a sequence between min_stmt and max_stmt correct SQL statements, otherwise None
    """
    if code is None:
        code = ""
    # Replaces every line comment by a sequence of spaces of the same length
    code_no_comments = re.sub(r"--.*$", lambda match_obj: " " * len(match_obj.group(0)), code, flags=re.MULTILINE)
    # Splits statements and replaces \r by spaces (only \n for newline)
    statements = [str(s).replace("\r", " ") for s in sqlparse.parse(code_no_comments)]  # Uses only \n for newline
    # Replaces the last ';' of each statement with spaces
    statements = [
        re.sub(r";\s*$", lambda match_obj: " " * len(match_obj.group(0)), s, flags=re.MULTILINE) for s in statements
    ]
    statements = replace_rest_stmt_blanks(statements)
    num_sql = len(statements)
    if (min_stmt and num_sql < min_stmt) or (max_stmt and num_sql > max_stmt):
        statements = None
    return statements


def random_str(size=8):
    """
    Creates a random string of 2*n hexadecimal letters from
    :param size: Length of the generated random string
    :return: Random string of 2*n hexadecimal letters
    """
    return secrets.token_hex(size)


def line_col_from_offset(code: str, offset: int):
    """
    Returns the line and columns of an offset in a code
    :param offset:
    :param code:
    :return: pair (int, int) of (line, col)
    """
    line = 0
    last_line_init = 0
    for i in range(min(offset, len(code))):
        # If the syntax error is at the end, the offset from Oracle is > length of code
        if code[i] == "\n":
            last_line_init = i + 1
            line += 1
    col = offset - last_line_init
    return line, col


def uniform_dict(dictionary):
    """
    Uses DjangoJSONEncoder to represent as strings those values that are not directly serialized (like datetime)
    :param dictionary: Python dictionary
    :return: Python dictionary with all the fields uniformly represented
    """
    string_rep = json.dumps(dictionary, cls=DjangoJSONEncoder)
    return json.loads(string_rep)


def get_sql_type_name(typename) -> str:
    """
    Get a simplified str representing an oracledb SQL data type
    :param typename: object representing the Oracle datatype as in
    https://python-oracledb.readthedocs.io/en/latest/user_guide/appendix_a.html#supported-oracle-database-data-types
    :return: simplified str representing the typename
    """
    return typenames_map.get(typename, typename.name.removeprefix("DB_TYPE_"))


def table_from_cursor(cursor):
    """
    Takes a cursor that has executed a SELECT statement and returns all the results
    in a dictionary. It checks if the number of columns in the cursor exceeds
    ORACLE_MAX_COLS or the number of rows exceeds ORACLE_MAX_ROWS. In those cases
    raises an ExecutorException with status code OracleStatusCode.TLE_USER_CODE
    :param cursor: DB cursor
    :return: a dictionary {'header':[[NAME:str, TYPE:str]], 'rows': [list]}
    """
    max_rows = int(os.environ["ORACLE_MAX_ROWS"])
    max_cols = int(os.environ["ORACLE_MAX_COLS"])
    table = {}

    if cursor.description is None:
        # It's the result of an SQL statement that do not return results (CREATE VIEW, for example)
        table["header"] = []
        table["rows"] = []
        return table  # return empty table (no columns, no rows)

    if len(cursor.description) > max_cols:
        logger.debug("TLE caused by too many columns in cursor")
        raise ExecutorException(OracleStatusCode.TLE_USER_CODE)
    table["header"] = [[e[0], get_sql_type_name(e[1])] for e in cursor.description]

    batch = cursor.fetchmany(numRows=max_rows)  # Takes MAX rows
    if cursor.fetchone():  # There are more rows
        logger.debug("TLE caused by too many rows in cursor")
        raise ExecutorException(OracleStatusCode.TLE_USER_CODE)
    table["rows"] = [list(e) for e in batch]

    return uniform_dict(table)  # Represents datetime as uniform strings


def get_all_tables(conn):
    """
    Returns a dictionary representing all the tables in the DB. It checks if the
    number of tables owned by the user exceeds ORACLE_MAX_TABLES, and raises an
    ExecutorException with status code OracleStatusCode.TLE_USER_CODE
    :param conn: DB connection
    :return: dictionary {table_name: TABLE}, where TABLE is the dictionary
             generated by table_from_cursor
    """
    with conn.cursor() as cursor:
        cursor.execute("SELECT table_name FROM USER_TABLES")
        tables = cursor.fetchmany(int(os.environ["ORACLE_MAX_TABLES"]))
        if cursor.fetchone():
            logger.debug("Too many tables in user DB")
            raise ExecutorException(OracleStatusCode.TLE_USER_CODE)
        tb_names = [e[0] for e in tables]
        db_dict = {}
        for table_name in tb_names:
            # https://docs.oracle.com/database/121/SQLRF/sql_elements008.htm#SQLRF51129
            # Quoted names should be embedded with "..." in order to work.
            # We try quoted versions, as USER_TABLES contain case sensitive names
            # NOTE: table names cannot be bound to parameters, so we use f-strings and trust its content
            # as they come directly from the schema
            # https://python-oracledb.readthedocs.io/en/latest/user_guide/bind.html#binding-column-and-table-names
            cursor.execute(f'SELECT * FROM "{table_name}"')  # nosec B608
            # Quoted name, succeeds even with unquoted names
            table = table_from_cursor(cursor)
            db_dict[table_name] = table

        return db_dict


def execute_select_statement(conn, statement):
    """
    Given a connection to an Oracle database, executes a string containing exactly ONE statement
    :param conn: Oracle connection
    :param statement: String containing one SQL Select statement
    :return: List with the results of the SELECT statement. It raises an IncorrectNumberOfSentences
             exception if 'statement' contains more than one SQL statement, and a
             cx_Oracle.DatabaseError if the execution of the statements is not correct
    """
    statements = clean_sql(statement)
    if len(statements) != 1:
        logger.debug("User %s - <<%s>> contains more than one SQL statement", conn.username, statement)
        raise ExecutorException(
            OracleStatusCode.NUMBER_STATEMENTS,
            f"The SQL query must have exactly one statement: <<{statement}>>",
        )

    with conn.cursor() as cursor:
        cursor.execute(statements[0])
        table = table_from_cursor(cursor)
    return table


def execute_sql_script(conn, script):
    """
    Given an Oracle connection, executes a script formed by one or more statements
    :param conn: Oracle connection
    :param script: String containing one or more SQL statements (DDL, DML, etc)
    :return: None. It raises a cx_Oracle.DatabaseError if the execution of any of the
             statements is not correct.
    """
    statements = clean_sql(script)
    if len(statements) > 0:
        with conn.cursor() as cursor:
            for statement in statements:
                cursor.execute(statement)
            conn.commit()


def get_compilation_errors(conn):
    """
    Extracts compilation errors from table SYS.USER_ERRORS and returns
    :param conn: Open Oracle connection
    :return: dict representing the table
    """
    with conn.cursor() as cursor:
        cursor.execute("""SELECT NAME "Nombre de procedimiento", LINE "Línea", POSITION "Posición",
                                 TEXT "Error detectado", ATTRIBUTE "Criticidad" 
                          FROM SYS.USER_ERRORS""")
        return table_from_cursor(cursor)


def is_tle_exception(error_msg):
    """Decides if the error_message from the Oracle exception can represent a timeout"""
    # Call timeout, connection closed and not connected
    return any(code in error_msg for code in ("DPY-4024", "DPY-4011", "DPY-1001"))


def build_dsn_tns():
    """Build a Data Source Name from values in the environment, using a service name: XE in Oracle XE,
    FREEPDB1 in Oracle Free (users cannot be created in the CDB root of Oracle Free, so the connection
    must go to its pluggable database)"""
    return oracledb.makedsn(
        os.environ["ORACLE_SERVER"],
        int(os.environ["ORACLE_PORT"]),
        service_name=os.environ["ORACLE_SERVICE_NAME"],
    )


# Seconds after which the user of an execution is considered abandoned, much longer than any execution
DANGLING_USER_AGE = 10 * 60


def gestor_timeout_ms():
    """Maximum time to obtain a connection of the admin user, and for each of its operations"""
    return int(os.environ["ORACLE_GESTOR_POOL_TIMEOUT_MS"])


def set_gestor_timeout(connection, _requested_tag):
    """Limits the time of the operations of a new connection of the pool. Otherwise, they would wait forever if Oracle
    does not answer"""
    connection.call_timeout = gestor_timeout_ms()


class Sandbox:
    """Connection of a temporary user, and what it is doing in order to explain the errors"""

    def __init__(self):
        self.conn = None
        self.state = OracleStatusCode.GET_ADMIN_CONNECTION
        self.statement = None  # User statement in execution

    def tables(self):
        """Content of all the tables"""
        self.state = OracleStatusCode.GET_ALL_TABLES
        tables = get_all_tables(self.conn)
        self.state = OracleStatusCode.EXECUTE_USER_CODE
        return tables

    def execute(self, cursor, statement):
        """Executes one statement of the user"""
        self.statement = statement
        cursor.execute(statement)

    def compile(self, cursor, definition):
        """Creates a function or procedure. Compilation errors must be checked because Oracle does not raise them"""
        self.execute(cursor, definition)
        errors = get_compilation_errors(self.conn)
        if errors["rows"]:
            raise ExecutorException(OracleStatusCode.COMPILATION_ERROR, message=errors, statement=definition)


class OracleExecutor:
    """Class to connect to Oracle DB and execute problems"""

    __USER_PREFIX = "lsql_"
    __CREATE_USER_SCRIPT = (
        'CREATE USER {} IDENTIFIED BY "{}" DEFAULT TABLESPACE {} TEMPORARY TABLESPACE TEMP QUOTA {}M ON {}'
    )
    __ROLE_NAME = "ROL_ESTUDIANTE_BD"
    __CREATE_ROLE_SCRIPT = f"CREATE ROLE {__ROLE_NAME}"
    __GRANT_PRIVILEGES_TO_ROLE_SCRIPT = (
        f"GRANT CREATE SESSION, CREATE TABLE, CREATE VIEW, CREATE SEQUENCE, "
        f"CREATE PROCEDURE, CREATE TRIGGER TO {__ROLE_NAME}"
    )
    __GRANT_ROLE_SCRIPT = f"GRANT {__ROLE_NAME} TO {{}}"
    __DROP_USER_SCRIPT = "DROP USER {} CASCADE"
    __USER_CONNECTIONS = """SELECT s.sid, s.serial#, s.username
                                FROM   gv$session s
                                       JOIN gv$process p ON p.addr = s.paddr AND p.inst_id = s.inst_id
                                WHERE  s.username = :username"""
    __DANGLING_CONDITION = "USERNAME LIKE 'LSQL\\_%' ESCAPE '\\' AND (SYSDATE-CREATED)*24*60*60 > :age_seconds"
    __DANGLING_USERS = f"SELECT USERNAME, CREATED FROM all_users WHERE {__DANGLING_CONDITION}"  # nosec B608
    __NUM_DANGLING_USERS = f"SELECT COUNT(USERNAME) FROM all_users WHERE {__DANGLING_CONDITION}"  # nosec B608
    __KILL_SESSION = """ALTER SYSTEM KILL SESSION '{},{}'"""
    __DB = None
    # gunicorn runs several threads per process: only one of them may create the pool
    __DB_LOCK = threading.Lock()

    @classmethod
    def get(cls):
        """Singleton DB. Throws ExecutorException if it is not possible to connect to Oracle, and the next call will
        try again. The wait is limited, also for the threads that wait for another one that is connecting"""
        if cls.__DB is None:
            if not cls.__DB_LOCK.acquire(timeout=gestor_timeout_ms() / 1000):
                logger.error("Timeout waiting for another thread that is connecting to Oracle")
                raise ExecutorException(OracleStatusCode.GET_ADMIN_CONNECTION, "Timeout connecting to Oracle")
            try:
                if cls.__DB is None:
                    cls.__DB = OracleExecutor()
            except oracledb.Error as excp:
                logger.error("Unable to connect to Oracle: %s", excp)
                raise ExecutorException(OracleStatusCode.GET_ADMIN_CONNECTION, str(excp)) from excp
            finally:
                cls.__DB_LOCK.release()
        return cls.__DB

    def __init__(self):
        """
        Creates a pool of connections with the admin user, taking the details from
        the configuration file. Throws oracledb.Error if it is not possible to
        connect to Oracle
        """
        self.dsn_tns = build_dsn_tns()
        self.connection_pool = oracledb.create_pool(
            user=os.environ["ORACLE_USER"],
            password=os.environ["ORACLE_PASS"],
            dsn=self.dsn_tns,
            # encoding='UTF-8', nencoding='UTF-8',
            # min=1,
            min=int(os.environ["ORACLE_MAX_GESTOR_CONNECTIONS"]),
            max=int(os.environ["ORACLE_MAX_GESTOR_CONNECTIONS"]),
            getmode=oracledb.POOL_GETMODE_TIMEDWAIT,
            wait_timeout=gestor_timeout_ms(),
            tcp_connect_timeout=gestor_timeout_ms() / 1000,
            session_callback=set_gestor_timeout,
        )
        try:
            self._ensure_role_exists()
        except oracledb.Error:
            # The next attempt creates another pool. Closing this one waits for the connections in progress, forever if
            # Oracle does not answer, so another thread does it
            threading.Thread(target=self.connection_pool.close, kwargs={"force": True}, daemon=True).start()
            raise
        logger.debug(
            "Created an OracleExecutor to %s with a pool of %s connections with a timeout of %s ms",
            self.dsn_tns,
            int(os.environ["ORACLE_MAX_GESTOR_CONNECTIONS"]),
            int(os.environ["ORACLE_GESTOR_POOL_TIMEOUT_MS"]),
        )
        self._clean_in_background()  # Users of executions that were interrupted

    def _ensure_role_exists(self):
        """
        Creates the role granted to every sandboxed student user, if it does not already exist.
        Re-applies the GRANT on every startup so the role's privileges always match this code,
        and tolerates a concurrent creation by another worker process (ORA-01921)
        """
        with self.connection_pool.acquire() as gestor, gestor.cursor() as cursor:
            try:
                cursor.execute(self.__CREATE_ROLE_SCRIPT)
            except oracledb.DatabaseError as excp:
                (oracle_error,) = excp.args
                if oracle_error.code != 1921:  # ORA-01921: role already exists
                    raise
            cursor.execute(self.__GRANT_PRIVILEGES_TO_ROLE_SCRIPT)

    def check(self):
        """Executes a minimal query and returns the version of the Oracle server. Throws oracledb.Error if Oracle
        is not working"""
        with self.connection_pool.acquire() as gestor, gestor.cursor() as cursor:
            cursor.execute("SELECT 1 FROM dual")
            cursor.fetchone()
            return f"Oracle {gestor.version}"

    def create_user(self, connection):
        """
        Creates a new user in the local Oracle DB with a random name and password. The user
        has acces to the TABLESPACE defined in the configuration file, and its username
        starts with a given prefix defined in the configuration file
        :param connection: Connection with privileges for creating users
        :return: A pair (username, password) of the created user
        """
        user_name = f"{self.__USER_PREFIX}{random_str(8)}"
        user_passwd = random_str(8)
        tablespace = os.environ["ORACLE_TABLESPACE"]
        # Without a quota, one submission can fill the disk of Oracle in a few seconds
        quota = int(os.environ.get("ORACLE_USER_QUOTA_MB", 50))
        create_script = self.__CREATE_USER_SCRIPT.format(user_name, user_passwd, tablespace, quota, tablespace)
        grant_script = self.__GRANT_ROLE_SCRIPT.format(user_name)

        with connection.cursor() as cursor:
            cursor.execute(create_script)
            cursor.execute(grant_script)
        return user_name, user_passwd

    def _clean_in_background(self):
        """Removes the abandoned users in another thread, to not delay the submissions"""
        threading.Thread(target=self.remove_dangling_users, args=[DANGLING_USER_AGE], daemon=True).start()

    def remove_dangling_users(self, age_seconds=60):
        """
        Removes all the LSQL_* users created more than 'age_seconds' ago
        :param age_seconds: (int) number of seconds
        :return: None
        """
        try:
            with self.connection_pool.acquire() as gestor, gestor.cursor() as cursor:
                cursor.execute(self.__DANGLING_USERS, age_seconds=age_seconds)
                for user, created in cursor.fetchall():
                    logger.info("Removing dangling user %s created at %s", user, created)
                    try:
                        cursor.execute(self.__USER_CONNECTIONS, username=user)
                        for sid, serial, _ in cursor.fetchall():
                            cursor.execute(self.__KILL_SESSION.format(sid, serial))
                        self.drop_user(user, gestor)
                    except oracledb.DatabaseError as excp:
                        # For example, if another process has already removed it
                        logger.error("Unable to remove dangling user %s. Reason: %s", user, excp)
        except oracledb.Error as excp:  # pragma: no cover
            logger.error("Unable to remove dangling users. Reason: %s", excp)

    def get_number_dangling_users(self, age_seconds=60):
        """
        Returns the number of dangling users, i.e., users created more than 'age_seconds' ago
        :param age_seconds: (int) number of seconds
        :return: (int), -1 if error
        """
        try:
            with self.connection_pool.acquire() as gestor, gestor.cursor() as cursor:
                cursor.execute(self.__NUM_DANGLING_USERS, age_seconds=age_seconds)
                (num,) = cursor.fetchone()
                return num
        except oracledb.DatabaseError as excp:  # pragma: no cover
            logger.error("Unable to get number of dangling users. Reason: %s", excp)
            return -1

    def drop_user(self, user_name, connection):
        """
        Removes a user from the Oracle local DB
        :param user_name: Name of the user to remove
        :param connection: Connection with priviledges to drop users
        :return: None
        """
        with connection.cursor() as cursor:
            drop_script = self.__DROP_USER_SCRIPT.format(user_name)
            cursor.execute(drop_script)

    def create_connection(self, user, passwd):
        """
        Creates an Oracle connection to localhost/xe using UTF-8
        :param user: Name of the Oracle user
        :param passwd: Password of the Oracle user
        :return: Oracle connection
        """
        return oracledb.connect(
            user=user, password=passwd, dsn=self.dsn_tns, tcp_connect_timeout=gestor_timeout_ms() / 1000
        )

    @contextmanager
    def _temporary_user(self, gestor):
        """Creates a user, and drops it with all its objects at the end"""
        user, passwd = self.create_user(gestor)
        try:
            yield user, passwd
        finally:
            try:
                self.drop_user(user, gestor)
            except oracledb.Error as excp:
                # Sometimes Oracle considers that the user is still connected after a TLE. It will be removed in a later
                # cleaning, when it is old enough. Now removes the previous ones, so they do not accumulate
                logger.warning("Unable to drop user %s, it will be removed later (%s)", user, excp)
                self._clean_in_background()

    @contextmanager
    def _sandbox(self, init_db, code=None):
        """
        Every execution is independent: it uses a new user, with the tables and data in init_db, that is dropped at
        the end. Transforms the errors of Oracle into ExecutorException
        :param init_db: (str, str) Pair of statements (create, insert) to create the tables and insert the initial data
        :param code: (str) User code, if the position of its errors is needed
        :return: Sandbox ready to execute the code of the user
        """
        creation, insertion = init_db
        sandbox = Sandbox()
        try:
            with self.connection_pool.acquire() as gestor:
                sandbox.state = OracleStatusCode.CREATE_USER
                with self._temporary_user(gestor) as (user, passwd):
                    sandbox.state = OracleStatusCode.GET_USER_CONNECTION
                    with self.create_connection(user, passwd) as sandbox.conn:
                        sandbox.conn.call_timeout = int(os.environ["ORACLE_STMT_TIMEOUT_MS"])
                        sandbox.state = OracleStatusCode.EXECUTE_CREATE
                        execute_sql_script(sandbox.conn, creation)
                        sandbox.state = OracleStatusCode.EXECUTE_INSERT
                        execute_insert_all(insertion, sandbox.conn)
                        sandbox.state = OracleStatusCode.EXECUTE_USER_CODE
                        yield sandbox
        except oracledb.Error as excp:
            state, statement, message = sandbox.state, sandbox.statement, str(excp)
            logger.info("Error when executing in Oracle: %s - %s - %s", state, message, statement)
            position = (0, 0)
            if is_tle_exception(message) and state in (
                OracleStatusCode.EXECUTE_USER_CODE,
                OracleStatusCode.EXECUTE_DISCRIMINANT_SELECT,
            ):
                state = OracleStatusCode.TLE_USER_CODE
            elif code and state == OracleStatusCode.EXECUTE_USER_CODE:
                position = line_col_from_offset(code, excp.args[0].offset)
            raise ExecutorException(state, message, statement, position) from excp

    # In the following methods, init_db is the pair of statements (create, insert) with the tables and initial data.
    # All of them throw ExecutorException in case of error

    def execute_select_test(self, init_db, select, output_db=False):
        """
        Executes one SELECT statement
        :return: {"result": result, "db": db}. result is a dictionary representing the statement result, and db is a
                 dictionary representing all the tables (None if not output_db)
        """
        with self._sandbox(init_db, select) as sandbox:
            sandbox.statement = select
            result = execute_select_statement(sandbox.conn, select)
            return {"result": result, "db": sandbox.tables() if output_db else None}

    def execute_dml_test(self, init_db, dml, *, pre_db=True, min_stmt=0, max_stmt=float("inf")):
        """
        Executes between min_stmt and max_stmt DML statements (insert, delete, update)
        :return: {'pre': DB, 'post': DB} state of the DB before (empty if not pre_db) and after executing dml
        """
        with self._sandbox(init_db) as sandbox:
            pre = sandbox.tables() if pre_db else {}
            statements = clean_sql(dml, min_stmt, max_stmt)
            if not statements:
                raise ExecutorException(
                    OracleStatusCode.NUMBER_STATEMENTS,
                    f"The SQL code must have between {min_stmt} and {max_stmt} statements: <<{dml}>>",
                )
            with sandbox.conn.cursor() as cursor:
                for stmt in statements:
                    sandbox.execute(cursor, stmt)
            sandbox.conn.commit()
            return {"pre": pre, "post": sandbox.tables()}

    # sqlparse does not consider the whole CREATE FUNCTION/PROCEDURE/TRIGGER as a single statement, so we cannot check
    # the minimum and maximum number of statements in the following kinds of problems :-(

    def execute_function_test(self, init_db, func_creation, tests):
        """
        Creates a function and executes some calls
        :param tests: (str) function calls separated by new lines
        :return: {'db': DB, 'results': dict} initial state of the DB and a dictionary {call: (result, type)}
        """
        with self._sandbox(init_db) as sandbox:
            db = sandbox.tables()
            results = {}
            with sandbox.conn.cursor() as cursor:
                sandbox.compile(cursor, func_creation)
                for call in filter(None, map(str.strip, tests.split("\n"))):
                    sandbox.statement = call
                    # NOTE: Function calls cannot be bound by parameters, so we use f-strings and trust its content
                    cursor.execute(f"SELECT {call} FROM DUAL")  # nosec B608
                    res_type = str(cursor.description[0][1])
                    results[call] = (cursor.fetchone()[0], res_type)
            return {"db": db, "results": results}

    def execute_proc_test(self, init_db, proc_creation, proc_call, pre_db=True):
        """
        Creates a procedure and invokes it
        :param proc_call: (str) "DECLARE ... BEGIN .. END;", can contain several calls
        :return: {'pre': DB, 'post': DB} state of the DB before defining the procedure (None if not pre_db) and after
                 invoking it
        """
        with self._sandbox(init_db) as sandbox:
            pre = sandbox.tables() if pre_db else None
            with sandbox.conn.cursor() as cursor:
                sandbox.compile(cursor, proc_creation)
                sandbox.execute(cursor, proc_call.strip())
            return {"pre": pre, "post": sandbox.tables()}

    def execute_trigger_test(self, init_db, trigger_definition, tests, pre_db=True):
        """
        Creates a trigger and executes some statements
        :param tests: (str) 1 or more DML statements that should invoke the trigger
        :return: {'pre': DB, 'post': DB} state of the DB before defining the trigger (None if not pre_db) and after
                 executing the tests
        """
        with self._sandbox(init_db) as sandbox:
            pre = sandbox.tables() if pre_db else None
            with sandbox.conn.cursor() as cursor:
                sandbox.execute(cursor, trigger_definition)
            try:
                execute_sql_script(sandbox.conn, tests)
            except oracledb.DatabaseError as excp:
                if "ORA-04098" not in str(excp):
                    raise
                # The compilation errors of the trigger are detected when firing it
                errors = get_compilation_errors(sandbox.conn)
                raise ExecutorException(
                    OracleStatusCode.COMPILATION_ERROR, message=errors, statement=trigger_definition
                ) from excp
            return {"pre": pre, "post": sandbox.tables()}

    def execute_discriminant_test(self, init_db, insertion_user, select_stmts):
        """
        Inserts the data of the user and executes a correct and an incorrect SELECT statement
        :param insertion_user: (str) Statements to insert data into tables from the user submission
        :param select_stmts: (str, str) Pair (correct, incorrect) of SELECT statements
        :return: {"result_correct": result, "result_incorrect": result} results of both statements
        """
        select_correct, select_incorrect = select_stmts
        with self._sandbox(init_db, insertion_user) as sandbox:
            sandbox.statement = insertion_user
            execute_sql_script(sandbox.conn, insertion_user)
            sandbox.state = OracleStatusCode.EXECUTE_DISCRIMINANT_SELECT
            return {
                "result_correct": execute_select_statement(sandbox.conn, select_correct),
                "result_incorrect": execute_select_statement(sandbox.conn, select_incorrect),
            }
