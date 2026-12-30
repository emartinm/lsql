"""
Copyright Enrique Martín <emartinm@ucm.es> 2020

Unit tests for the connection and execution of statements using the Oracle DB
"""

import os
import socket
import threading
import time
from unittest.mock import patch

import oracledb
from django.test import TestCase

from judge.exceptions import ExecutorException
from judge.models import (
    Collection,
    DiscriminantProblem,
    DMLProblem,
    FunctionProblem,
    ProcProblem,
    SelectProblem,
    TriggerProblem,
)
from judge.oracle_driver import (
    OracleExecutor,
    clean_sql,
    create_insert_all,
    line_col_from_offset,
)
from judge.types import OracleStatusCode, VerdictCode

SELECT_TLE = """
        SELECT a, AVG(b), MAX(b), AVG(c), AVG(d)
        FROM (select 8 AS a, sqrt(8) as b from dual connect by level <= 15000)
             CROSS JOIN
             (select 8 as c, sqrt(8) as d from dual connect by level <= 15000)
        GROUP BY a;"""


class OracleTest(TestCase):
    """Tests for oracle_driver"""

    ROLE_NAME = "ROL_ESTUDIANTE_BD"
    ROLE_PRIVILEGES = {
        "CREATE SESSION",
        "CREATE TABLE",
        "CREATE VIEW",
        "CREATE SEQUENCE",
        "CREATE PROCEDURE",
        "CREATE TRIGGER",
    }

    def assert_executor_exception(self, function, status_code):
        """Checks if executing the nullary function raises an ExecutorException with the expected status_code"""
        with self.assertRaises(ExecutorException) as ctx:
            function()
        self.assertEqual(ctx.exception.error_code, status_code)

    def test_connection_errors(self):
        """If Oracle does not answer, get() fails in a limited time and the next call tries again"""
        oracle = OracleExecutor.get()
        lock = OracleExecutor._OracleExecutor__DB_LOCK
        silent = socket.create_server(("localhost", 0))  # Accepts connections but never answers
        self.addCleanup(silent.close)
        self.addCleanup(setattr, OracleExecutor, "_OracleExecutor__DB", oracle)
        OracleExecutor._OracleExecutor__DB = None
        environ = {"ORACLE_PORT": str(silent.getsockname()[1]), "ORACLE_GESTOR_POOL_TIMEOUT_MS": "500"}
        with patch.dict(os.environ, environ):
            start = time.monotonic()
            self.assert_executor_exception(OracleExecutor.get, OracleStatusCode.GET_ADMIN_CONNECTION)
            self.assertFalse(lock.locked())
            with lock:  # Another thread is connecting
                self.assert_executor_exception(OracleExecutor.get, OracleStatusCode.GET_ADMIN_CONNECTION)
            self.assertLess(time.monotonic() - start, 10)
        self.assertRegex(OracleExecutor.get().check(), "^Oracle ")
        OracleExecutor.get().connection_pool.close(force=True)

    def test_ensure_role_exists_creates_role_with_expected_privileges(self):
        """When ROL_ESTUDIANTE_BD does not exist, _ensure_role_exists() must create it
        and grant it exactly the privileges needed by sandboxed student users"""
        oracle = OracleExecutor.get()
        gestor = oracle.connection_pool.acquire()
        with gestor.cursor() as cursor:
            cursor.execute(f"DROP ROLE {self.ROLE_NAME}")
        oracle.connection_pool.release(gestor)

        oracle._ensure_role_exists()

        gestor = oracle.connection_pool.acquire()
        with gestor.cursor() as cursor:
            cursor.execute("SELECT COUNT(*) FROM DBA_ROLES WHERE ROLE = :role_name", role_name=self.ROLE_NAME)
            (count,) = cursor.fetchone()
            cursor.execute("SELECT PRIVILEGE FROM ROLE_SYS_PRIVS WHERE ROLE = :role_name", role_name=self.ROLE_NAME)
            privileges = {row[0] for row in cursor.fetchall()}
        oracle.connection_pool.release(gestor)

        self.assertEqual(count, 1)
        self.assertSetEqual(privileges, self.ROLE_PRIVILEGES)

    def test_ensure_role_exists_idempotent_when_role_already_exists(self):
        """Calling _ensure_role_exists() when ROL_ESTUDIANTE_BD already exists must not raise
        (tolerating ORA-01921) and must re-apply the privileges GRANT"""
        oracle = OracleExecutor.get()  # Already created ROL_ESTUDIANTE_BD as part of __init__

        oracle._ensure_role_exists()

        gestor = oracle.connection_pool.acquire()
        with gestor.cursor() as cursor:
            cursor.execute("SELECT COUNT(*) FROM DBA_ROLES WHERE ROLE = :role_name", role_name=self.ROLE_NAME)
            (count,) = cursor.fetchone()
        oracle.connection_pool.release(gestor)
        self.assertEqual(count, 1)  # Still exactly one role, not duplicated nor removed

    def test_ensure_role_exists_reraises_unexpected_database_error(self):
        """_ensure_role_exists() must propagate any DatabaseError from CREATE ROLE that is not
        'role already exists' (ORA-01921), e.g. an invalid role name"""
        oracle = OracleExecutor.get()
        original_script = oracle._OracleExecutor__CREATE_ROLE_SCRIPT
        # Unquoted identifiers cannot start with a digit, so this always fails with a code != 1921
        oracle._OracleExecutor__CREATE_ROLE_SCRIPT = "CREATE ROLE 1_INVALID_ROLE_NAME"
        try:
            with self.assertRaises(oracledb.DatabaseError):
                oracle._ensure_role_exists()
        finally:
            oracle._OracleExecutor__CREATE_ROLE_SCRIPT = original_script

    def test_empty_clean_code(self):
        """Test for cleaning a null SQL code"""
        self.assertEqual(clean_sql(None), [])

    def test_clean_sql(self):
        """Test for cleaning SQL code with several lines and interleaved comments"""
        codes = [
            (
                "\n   \n  --hello\n   SELECT *\n\n  \n \n FROM Club     ;",
                ["\n   \n         \n   SELECT *\n\n  \n \n FROM Club      "],
            ),
            (
                "\n--comment   \n  --hola\n   SELECT *\n\n  \n \n FROM Club     ;--mas",
                ["\n            \n        \n   SELECT *\n\n  \n \n FROM Club           "],
            ),
            (
                "\n  --hello\n  \n  ---hi hi \nUPDATE Club\nSET Atletas = 2000;  --something\n   \n \n --hola   "
                "\nUPDATE Club\nSET Atletas = 107;",
                [
                    "\n         \n  \n           \nUPDATE Club\nSET Atletas = 2000              \n   \n \n          "
                    "\n           \n                  ",
                    "\n         \n  \n           \n           \n                                \n   \n \n          "
                    "\nUPDATE Club\nSET Atletas = 107 ",
                ],
            ),
        ]
        for code, clean in codes:
            cleaned = clean_sql(code)
            self.assertEqual(cleaned, clean)
            for stmt in cleaned:
                # Every extended statement must have the same length as the original complete code
                self.assertEqual(len(code), len(stmt))

    def test_select(self):
        """Tests for SelectProblem.judge()"""
        collection = Collection()
        collection.save()
        create = """CREATE TABLE "Nombre Club" (
                        CIF CHAR(9) PRIMARY KEY, -- No puede ser NULL
                        Nombre VARCHAR2(40) NOT NULL UNIQUE,
                        Sede VARCHAR2(30) NOT NULL,
                        Num_Socios NUMBER(10,0) NOT NULL,
                        CONSTRAINT NumSociosPositivos CHECK (Num_Socios >= 0)
                    );"""
        insert = """INSERT INTO "Nombre Club" VALUES ('11111111X', 'Real Madrid CF', 'Concha Espina', 70000);
                    INSERT INTO "Nombre Club" VALUES ('11111112X', 'Futbol Club Barcelona', 'Aristides Maillol', 80000);
                    INSERT INTO "Nombre Club" VALUES ('11111113X', 'PSG', 'Rue du Commandant Guilbaud', 1000);"""
        solution = 'SELECT * FROM "Nombre Club";'
        oracle = OracleExecutor.get()
        problem = SelectProblem(
            title_md="Test Select",
            text_md="bla bla bla",
            create_sql=create,
            insert_sql=insert,
            collection=collection,
            author=None,
            check_order=False,
            solution=solution,
        )
        problem.clean()  # Needed to compute extra HTML fields and solutions
        problem.save()

        # Time-limit
        tle = SELECT_TLE
        # No SQL injection, the value inserted must be an integer
        nrows = int(os.environ["ORACLE_MAX_ROWS"]) + 1
        ncols = int(os.environ["ORACLE_MAX_COLS"]) + 1
        too_many_rows = f"select * from dual connect by level <= {nrows};"  # nosec B608
        too_many_cols = f"select {','.join(['1'] * ncols)} from dual;"  # nosec B608
        self.assert_executor_exception(lambda: problem.judge(tle, oracle), OracleStatusCode.TLE_USER_CODE)
        self.assert_executor_exception(lambda: problem.judge(too_many_rows, oracle), OracleStatusCode.TLE_USER_CODE)
        self.assert_executor_exception(lambda: problem.judge(too_many_cols, oracle), OracleStatusCode.TLE_USER_CODE)

        # Validation error (only one statement supported)
        self.assert_executor_exception(lambda: problem.judge("", oracle), OracleStatusCode.NUMBER_STATEMENTS)
        self.assert_executor_exception(
            lambda: problem.judge('SELECT * FROM "Nombre Club"; SELECT * FROM "Nombre Club"', oracle),
            OracleStatusCode.NUMBER_STATEMENTS,
        )

        # Runtime error
        self.assert_executor_exception(
            lambda: problem.judge('SELECT * from "Nombre ClubE"', oracle),
            OracleStatusCode.EXECUTE_USER_CODE,
        )
        self.assert_executor_exception(
            lambda: problem.judge("SELECT * from Club", oracle), OracleStatusCode.EXECUTE_USER_CODE
        )
        self.assert_executor_exception(
            lambda: problem.judge("SELECT * FROM", oracle), OracleStatusCode.EXECUTE_USER_CODE
        )

        # Correct solution
        self.assertEqual(problem.judge(solution, oracle)[0], VerdictCode.AC)
        self.assertEqual(
            problem.judge('SELECT CIF, NOmbre, Sede, Num_Socios FROM "Nombre Club"', oracle)[0],
            VerdictCode.AC,
        )
        self.assertEqual(
            problem.judge('SELECT * FROM "Nombre Club" ORDER BY Num_Socios ASC', oracle)[0],
            VerdictCode.AC,
        )

        # Incorrect solution
        self.assertEqual(problem.judge('SELECT CIF FROM "Nombre Club"', oracle)[0], VerdictCode.WA)
        self.assertEqual(
            problem.judge('SELECT * FROM "Nombre Club" WHERE Num_Socios < 50000', oracle)[0],
            VerdictCode.WA,
        )

    def test_dml(self):
        """Tests for DMLProblem.judge()"""
        collection = Collection()
        collection.save()
        create = """CREATE TABLE Club(
                        CIF CHAR(9) PRIMARY KEY, -- No puede ser NULL
                        Nombre VARCHAR2(40) NOT NULL UNIQUE,
                        Sede VARCHAR2(30) NOT NULL,
                        Num_Socios NUMBER(10,0) NOT NULL,
                        CONSTRAINT NumSociosPositivos CHECK (Num_Socios >= 0)
                    );"""
        insert = """INSERT INTO Club VALUES ('11111111X', 'Real Madrid CF', 'Concha Espina', 70000);
                    INSERT INTO Club VALUES ('11111112X', 'Futbol Club Barcelona', 'Aristides Maillol', 80000);
                    INSERT INTO Club VALUES ('11111113X', 'PSG', 'Rue du Commandant Guilbaud', 1000);"""
        solution = """INSERT INTO Club VALUES ('11111114X', 'Real Betis Balompié', 'Av. de Heliópolis, s/n', 45000);
                      INSERT INTO Club VALUES ('11111115X', 'Un otro equipo', 'Calle falsa, 123', 25478);"""
        incorrect1 = """INSERT INTO Club VALUES ('11111114X', 'Real Betis Balompié', 'Av. de Heliópolis, s/n', 45001);
                        INSERT INTO Club VALUES ('11111115X', 'Un otro equipo', 'Calle falsa, 123', 25478);"""
        incorrect2 = """INSERT INTO Club VALUES ('11111114X', 'Real Betis Balompié', 'Av. de Heliópolis, s/n', 45000);
                        INSERT INTO Club VALUES ('11111115Z', 'Un otro equipo', 'Calle falsa, 123', 25478);"""
        syntax_err = """INSERT INTO Club VALUES ('11111114X', 'Real Betis Balompié', 'Av. de Heliópolis, s/n', 45000);
                        INSERT INTO Club VALUE ('11111115X', 'Un otro equipo', 'Calle falsa, 123', 25478);"""
        solution_order = """
          INSERT INTO Club VALUES ('11111115X', 'Un otro equipo', 'Calle falsa, 123', 25478);
          INSERT INTO Club VALUES ('11111114X', 'Real Betis Balompié', 'Av. de Heliópolis, s/n', 45000);
        """
        # Time-limit
        tle = """
            INSERT INTO Club
                SELECT CIF, MIN(Nombre) AS nombre, MAX(Sede) as sede, AVG(Num_socios) as Num_socios
                FROM (select '00000000X' AS CIF, 'a' as Nombre from dual connect by level <= 15000)
                     CROSS JOIN
                     (select 'b' as Sede, 56789 AS Num_Socios from dual connect by level <= 15000)
                GROUP BY CIF;"""
        # Creates a table with ORACLE_MAX_ROWS + 1 rows
        # No SQL injection, the value inserted must be an integer
        too_many_rows = f"""
            INSERT INTO Club
            SELECT level || '3333X', level || 'a', 'b', 45 from dual 
            connect by level <= {int(os.environ["ORACLE_MAX_ROWS"]) + 1};
            """  # nosec B608
        # Create a table with ORACLE_MAX_COLS + 1 columns
        cols = (f"col{i} NUMBER" for i in range(int(os.environ["ORACLE_MAX_COLS"]) + 1))
        too_many_cols = "CREATE TABLE Test( " + ", ".join(cols) + ");"

        # Creates ORACLE_MAX_TABLES + 1 tables
        too_many_tables = ""
        too_many_tables = "; ".join(
            f"CREATE TABLE table{i}(n NUMBER)" for i in range(int(os.environ["ORACLE_MAX_TABLES"]) + 1)
        )

        oracle = OracleExecutor.get()
        problem = DMLProblem(
            title_md="Test DML",
            text_md="bla bla bla",
            create_sql=create,
            insert_sql=insert,
            collection=collection,
            min_stmt=2,
            max_stmt=2,
            author=None,
            check_order=False,
            solution=solution,
        )
        problem2 = DMLProblem(
            title_md="DML problem",
            text_md="bla bla bla",
            create_sql=create,
            insert_sql=insert,
            collection=collection,
            min_stmt=0,
            max_stmt=100,
            author=None,
            check_order=False,
            solution=solution,
        )
        problem.clean()  # Needed to compute extra fields and solutions
        problem.save()
        problem2.clean()
        problem.save()

        # Validation error (there should be exactly 2 statements)
        self.assert_executor_exception(
            lambda: problem.judge("INSERT INTO Club VALUES ('11111114X', 'R', 'A', 45000)", oracle),
            OracleStatusCode.NUMBER_STATEMENTS,
        )
        self.assert_executor_exception(
            lambda: problem.judge(
                """INSERT INTO Club VALUES ('11111114X', 'R', 'A', 45000);
                                     INSERT INTO Club VALUES ('11111114X', 'R', 'A', 45000);
                                     INSERT INTO Club VALUES ('11111114X', 'R', 'A', 45000)""",
                oracle,
            ),
            OracleStatusCode.NUMBER_STATEMENTS,
        )

        # Runtime error
        self.assert_executor_exception(
            lambda: problem.judge(
                """INSERT Club VALUES ('11111114X', 'R', 'A', 45000);
                                     INSERT INTO Club VALUES ('11111114X', 'R', 'A', 45000);""",
                oracle,
            ),
            OracleStatusCode.EXECUTE_USER_CODE,
        )
        self.assert_executor_exception(
            lambda: problem.judge(
                """INSERT INTO Club VALUES ('11111114X', 'R', 'A', 45000);
                                     INSERT Club VALUES ('11111114X', 'R', 'A', 45000);""",
                oracle,
            ),
            OracleStatusCode.EXECUTE_USER_CODE,
        )
        self.assert_executor_exception(lambda: problem.judge(syntax_err, oracle), OracleStatusCode.EXECUTE_USER_CODE)

        # Correct solution
        self.assertEqual(problem.judge(solution, oracle)[0], VerdictCode.AC)
        self.assertEqual(problem.judge(solution_order, oracle)[0], VerdictCode.AC)

        # Incorrect solution
        self.assertEqual(problem.judge(incorrect1, oracle)[0], VerdictCode.WA)
        self.assertEqual(problem.judge(incorrect2, oracle)[0], VerdictCode.WA)

        # Time-limit
        self.assert_executor_exception(lambda: problem2.judge(tle, oracle), OracleStatusCode.TLE_USER_CODE)
        self.assert_executor_exception(lambda: problem2.judge(too_many_rows, oracle), OracleStatusCode.TLE_USER_CODE)
        self.assert_executor_exception(lambda: problem2.judge(too_many_cols, oracle), OracleStatusCode.TLE_USER_CODE)

        # Too many tables
        self.assert_executor_exception(lambda: problem2.judge(too_many_tables, oracle), OracleStatusCode.TLE_USER_CODE)

    def test_function(self):
        """Tests for FunctionProblem.judge()"""
        collection = Collection()
        collection.save()
        create = ""
        insert = ""
        solution = """
            CREATE OR REPLACE FUNCTION golesLocal(resultado VARCHAR2) RETURN NUMBER IS
                posGuion NUMBER;
                golesStr VARCHAR2(3);
            BEGIN
                posGuion := INSTR(resultado, '-');
                golesStr := SUBSTR(resultado, 0, posGuion - 1);
                RETURN TO_NUMBER(golesStr); 
            END;"""
        calls = """
                golesLocal('2-1')
                golesLocal('0-1')
                golesLocal('12-13')
                golesLocal('117-99')
                """

        # Function definition is syntactically incorrect
        compile_error = """
            CREATE OR REPLACE FUNCTION golesLocal(resultado VARCHAR2) RETURN NUMBER IS
                posGuion NUMBER;
                golesStr VARCHAR2(3);
            BEGIN
                posGuion := INSTR(resultado, '-');
                golesStr := SUBSTR(resultado, 0, posGuion - 1; -- missing bracket
                RETURN TO_NUMBER(golesStr); 
            END;"""
        # The execution produces a division by zero
        runtime_error1 = """
            CREATE OR REPLACE FUNCTION golesLocal(resultado VARCHAR2) RETURN NUMBER IS
                posGuion NUMBER;
                golesStr VARCHAR2(3);
            BEGIN
                RETURN 1 / 0; 
            END;"""
        # The function parameter (NUMBER) does not match the actual value (VARCHAR)
        runtime_error2 = """
            CREATE OR REPLACE FUNCTION golesLocal(resultado NUMBER) RETURN NUMBER IS
            BEGIN
                RETURN resultado; 
            END;"""
        # Returns 2x the expected value
        wrong_answer = """
            CREATE OR REPLACE FUNCTION golesLocal(resultado VARCHAR2) RETURN NUMBER IS
                posGuion NUMBER;
                golesStr VARCHAR2(3);
            BEGIN
                posGuion := INSTR(resultado, '-');
                golesStr := SUBSTR(resultado, 0, posGuion - 1);
                RETURN TO_NUMBER(golesStr) * 2; -- Doubled 
            END;"""
        # Returns the correct value as VARCHAR instead of INTEGER
        wrong_answer2 = """
            CREATE OR REPLACE FUNCTION golesLocal(resultado VARCHAR2) RETURN VARCHAR IS
                posGuion NUMBER;
                golesStr VARCHAR2(3);
            BEGIN
                posGuion := INSTR(resultado, '-');
                golesStr := SUBSTR(resultado, 0, posGuion - 1);
                RETURN golesStr; -- VARCHAR 
            END;"""
        # Waits for 11 seconds
        tle = """
                CREATE OR REPLACE FUNCTION golesLocal(resultado VARCHAR2) RETURN NUMBER IS
                    IN_TIME INT := 11; --num seconds
                    v_now DATE;
                BEGIN
                    SELECT SYSDATE INTO v_now FROM DUAL;
                    LOOP
                        EXIT WHEN v_now + (IN_TIME * (1/86400)) <= SYSDATE;
                    END LOOP;  
                    RETURN 54;
                END;"""
        bad_name = """
                    CREATE OR REPLACE FUNCTION golesLocalES(resultado VARCHAR2) RETURN NUMBER IS
                        posGuion NUMBER;
                        golesStr VARCHAR2(3);
                    BEGIN
                        posGuion := INSTR(resultado, '-');
                        golesStr := SUBSTR(resultado, 0, posGuion - 1);
                        RETURN TO_NUMBER(golesStr); 
                    END;"""
        oracle = OracleExecutor.get()
        problem = FunctionProblem(
            title_md="Test Function",
            text_md="bla bla bla",
            create_sql=create,
            insert_sql=insert,
            collection=collection,
            author=None,
            solution=solution,
            calls=calls,
        )
        problem.clean()  # Needed to compute extra HTML fields and solutions
        problem.save()

        # Time-limit
        self.assert_executor_exception(lambda: problem.judge(tle, oracle), OracleStatusCode.TLE_USER_CODE)

        # Error when compiling user function
        self.assert_executor_exception(lambda: problem.judge(compile_error, oracle), OracleStatusCode.COMPILATION_ERROR)

        # Error when invoking user function
        self.assert_executor_exception(
            lambda: problem.judge(runtime_error1, oracle), OracleStatusCode.EXECUTE_USER_CODE
        )
        self.assert_executor_exception(
            lambda: problem.judge(runtime_error2, oracle), OracleStatusCode.EXECUTE_USER_CODE
        )
        self.assert_executor_exception(lambda: problem.judge(bad_name, oracle), OracleStatusCode.EXECUTE_USER_CODE)

        # Correct solution
        self.assertEqual(problem.judge(solution, oracle)[0], VerdictCode.AC)

        # Incorrect solution
        self.assertEqual(problem.judge(wrong_answer, oracle)[0], VerdictCode.WA)
        self.assertEqual(problem.judge(wrong_answer2, oracle)[0], VerdictCode.WA)

    def test_proc(self):
        """Tests for ProcProblem.judge()"""
        collection = Collection()
        collection.save()
        create = """CREATE TABLE Club(
                        CIF CHAR(9) PRIMARY KEY, -- No puede ser NULL
                        Nombre VARCHAR2(40) NOT NULL UNIQUE,
                        Sede VARCHAR2(30) NOT NULL,
                        Num_Socios NUMBER(10,0) NOT NULL,
                        CONSTRAINT NumSociosPositivos CHECK (Num_Socios >= 0)
                    );"""
        insert = """INSERT INTO Club VALUES ('11111111X', 'Real Madrid CF', 'Concha Espina', 70000);
                    INSERT INTO Club VALUES ('11111112X', 'Futbol Club Barcelona', 'Aristides Maillol', 80000);
                    INSERT INTO Club VALUES ('11111113X', 'PSG', 'Rue du Commandant Guilbaud', 1000);"""
        solution = """
            CREATE OR REPLACE PROCEDURE inserta(x NUMBER) IS
                num_equipos NUMBER;
            BEGIN
                SELECT COUNT(*) INTO num_equipos FROM Club;
                INSERT INTO CLUB VALUES ('22222222X', 'A', 'B', num_equipos + x);
            END;"""
        call = """BEGIN
  inserta(4);
END;"""

        # Time-limit
        tle = """
                CREATE OR REPLACE PROCEDURE inserta(x NUMBER) IS
                    num_equipos NUMBER;
                    IN_TIME INT := 11; --num seconds
                    v_now DATE;
                BEGIN
                    SELECT SYSDATE INTO v_now FROM DUAL;
                    SELECT COUNT(*) INTO num_equipos FROM Club;
                    LOOP
                        EXIT WHEN v_now + (IN_TIME * (1/86400)) <= SYSDATE;
                    END LOOP;  
                    INSERT INTO CLUB VALUES ('22222222X', 'A', 'B', num_equipos + x);
                END;"""
        # Error in the procedure code
        compile_error = """
                CREATE OR REPLACE PROCEDURE inserta(x NUMBER) IS
                    num_equipos NUMBER;
                BEGIN
                    SELECT SYSDATE INTO v_now DUAL; -- Falta FROM
                    INSERT INTO CLUB VALUES ('22222222X', 'A', 'B', num_equipos + x);
                END;"""
        # Division by zero
        runtime_error1 = """
                CREATE OR REPLACE PROCEDURE inserta(x NUMBER) IS
                    num_equipos NUMBER;
                BEGIN
                    SELECT COUNT(*) INTO num_equipos FROM Club;
                    INSERT INTO CLUB VALUES ('22222222X', 'A', 'B', num_equipos / 0); -- Division by zero
                END;"""
        # Incompatible type in parameter
        runtime_error2 = """
                CREATE OR REPLACE PROCEDURE inserta(x DATE) IS -- Incorrect parameter when invoked
                    num_equipos NUMBER;
                BEGIN
                    SELECT COUNT(*) INTO num_equipos FROM Club;
                    INSERT INTO CLUB VALUES ('22222222X', 'A', 'B', num_equipos);
                END;"""
        wrong_answer = """
            CREATE OR REPLACE PROCEDURE inserta(x NUMBER) IS
                num_equipos NUMBER;
            BEGIN
                SELECT COUNT(*) INTO num_equipos FROM Club;
                INSERT INTO CLUB VALUES ('22222222X', 'A', 'B', num_equipos + x + 2);
            END;"""
        bad_name = """
                    CREATE OR REPLACE PROCEDURE insertaR(x NUMBER) IS
                        num_equipos NUMBER;
                    BEGIN
                        SELECT COUNT(*) INTO num_equipos FROM Club;
                        INSERT INTO CLUB VALUES ('22222222X', 'A', 'B', num_equipos + x);
                    END;"""

        oracle = OracleExecutor.get()
        problem = ProcProblem(
            title_md="Test Function",
            text_md="bla bla bla",
            create_sql=create,
            insert_sql=insert,
            collection=collection,
            author=None,
            solution=solution,
            proc_call=call,
        )
        problem.clean()  # Needed to compute extra HTML fields and solutions
        problem.save()

        # Time-limit
        self.assert_executor_exception(lambda: problem.judge(tle, oracle), OracleStatusCode.TLE_USER_CODE)

        # Error when compiling user function
        self.assert_executor_exception(lambda: problem.judge(compile_error, oracle), OracleStatusCode.COMPILATION_ERROR)

        # Error when invoking user function
        self.assert_executor_exception(
            lambda: problem.judge(runtime_error1, oracle), OracleStatusCode.EXECUTE_USER_CODE
        )
        self.assert_executor_exception(
            lambda: problem.judge(runtime_error2, oracle), OracleStatusCode.EXECUTE_USER_CODE
        )
        self.assert_executor_exception(lambda: problem.judge(bad_name, oracle), OracleStatusCode.EXECUTE_USER_CODE)

        # Correct solution
        self.assertEqual(problem.judge(solution, oracle)[0], VerdictCode.AC)

        # Incorrect solution
        self.assertEqual(problem.judge(wrong_answer, oracle)[0], VerdictCode.WA)

    def test_trigger(self):
        """Tests for TriggerProblem.judge()"""
        collection = Collection()
        collection.save()
        create = """CREATE TABLE Club(
                        CIF CHAR(9) PRIMARY KEY, -- No puede ser NULL
                        Nombre VARCHAR2(40) NOT NULL UNIQUE,
                        Sede VARCHAR2(30) NOT NULL,
                        Num_Socios NUMBER(10,0) NOT NULL,
                        CONSTRAINT NumSociosPositivos CHECK (Num_Socios >= 0)
                    );"""
        insert = """INSERT INTO Club VALUES ('11111111X', 'Real Madrid CF', 'Concha Espina', 70000);
                    INSERT INTO Club VALUES ('11111112X', 'Futbol Club Barcelona', 'Aristides Maillol', 80000);
                    INSERT INTO Club VALUES ('11111113X', 'PSG', 'Rue du Commandant Guilbaud', 1000);"""
        solution = """
            CREATE OR REPLACE TRIGGER IncrementaNumSocios
            BEFORE INSERT OR UPDATE
            ON Club FOR EACH ROW
            DECLARE
                numClubes NUMBER;
            BEGIN
                SELECT 4000 INTO numClubes FROM DUAL;
                :NEW.Num_Socios := :NEW.Num_Socios + numClubes * 100;
            END;"""
        tests = """
            INSERT INTO Club VALUES ('22222222X', 'FALSO', 'Calle', 30000);
            UPDATE Club SET Num_Socios = 70000 WHERE CIF = '11111113X';"""

        # Time-limit
        tle = """
            CREATE OR REPLACE TRIGGER IncrementaNumSocios
            BEFORE INSERT OR UPDATE
            ON Club FOR EACH ROW
            DECLARE
                numClubes NUMBER;
                IN_TIME INT := 11; --num seconds
                v_now DATE;
            BEGIN
                LOOP
                    EXIT WHEN v_now + (IN_TIME * (1/86400)) <= SYSDATE;
                END LOOP;  
                SELECT 4000 INTO numClubes FROM DUAL;
                :NEW.Num_Socios := :NEW.Num_Socios + numClubes * 100;
            END;"""
        # Error in the trigger code
        compile_error = """
            CREATE OR REPLACE TRIGGER IncrementaNumSocios
            BEFORE INSERT OR UPDATE
            ON Club FOR EACH ROW
            DECLARE
                numClubes NUMBER;
            BEGIN
                SELECT 4000 INTO numClubes FROM DUAL;
                :NEW.Num_Socios := :NEW.Num_Socios + numClubes 100; -- missing operator
            END;"""
        # Division by zero
        runtime_error = """
            CREATE OR REPLACE TRIGGER IncrementaNumSocios
            BEFORE INSERT OR UPDATE
            ON Club FOR EACH ROW
            DECLARE
                numClubes NUMBER;
            BEGIN
                SELECT 4000 INTO numClubes FROM DUAL;
                :NEW.Num_Socios := :NEW.Num_Socios + numClubes / 0;
            END;"""
        wrong_answer = """
            CREATE OR REPLACE TRIGGER IncrementaNumSocios
            BEFORE INSERT OR UPDATE
            ON Club FOR EACH ROW
            DECLARE
                numClubes NUMBER;
            BEGIN
                SELECT 4000 INTO numClubes FROM DUAL;
                :NEW.Num_Socios := :NEW.Num_Socios + numClubes * 10000;
            END;"""

        oracle = OracleExecutor.get()
        problem = TriggerProblem(
            title_md="Test Function",
            text_md="bla bla bla",
            create_sql=create,
            insert_sql=insert,
            collection=collection,
            author=None,
            solution=solution,
            tests=tests,
        )
        problem.clean()  # Needed to compute extra HTML fields and solutions
        problem.save()

        # Time-limit
        self.assert_executor_exception(lambda: problem.judge(tle, oracle), OracleStatusCode.TLE_USER_CODE)

        # Error when compiling user function
        self.assert_executor_exception(lambda: problem.judge(compile_error, oracle), OracleStatusCode.COMPILATION_ERROR)

        # Error when invoking user function
        self.assert_executor_exception(lambda: problem.judge(runtime_error, oracle), OracleStatusCode.EXECUTE_USER_CODE)

        # Correct solution
        self.assertEqual(problem.judge(solution, oracle)[0], VerdictCode.AC)

        # Incorrect solution
        self.assertEqual(problem.judge(wrong_answer, oracle)[0], VerdictCode.WA)

    def test_discriminant(self):
        """Tests for DiscriminantProblem.judge(): clubs with more than 1000 followers"""
        collection = Collection()
        collection.save()
        create = """CREATE TABLE Club(
                      CIF CHAR(9) PRIMARY KEY, -- No puede ser NULL
                      Nombre VARCHAR2(40) NOT NULL UNIQUE,
                      Sede VARCHAR2(30) NOT NULL,
                      Num_Socios NUMBER(10,0) NOT NULL,
                      CONSTRAINT NumSociosPositivos CHECK (Num_Socios >= 0)
                    );"""
        insert = """INSERT INTO Club VALUES ('11111111X', 'RMCF', 'Concha Espina', 70000);
                    INSERT INTO Club VALUES ('11111112X', 'FCB', 'Aristides Maillol', 80000);
                    INSERT INTO Club VALUES ('11111113X', 'PSG', 'Rue du Commandant Guilbaud', 1000);"""
        correct_query = "SELECT * FROM Club WHERE Num_Socios >= 1000;"
        incorrect_query = "SELECT * FROM Club;"

        # User solutions
        accepted = "INSERT INTO Club VALUES ('11111114X', 'XXX', 'YYY', 300)"
        wrong_answer = "INSERT INTO Club VALUES ('11111114X', 'XXX', 'YYY', 3000)"
        runtime_error = [
            "INSERT INTO Club VALUES ('11111114X', 'XXX', 'YYY', 'AAA')",
            "INSERT INTO Club VALUES ('11111114X', 'XXX', 'YYY')",
            "INSERT INTO Club VALUES ()",
            "INSERT INT Club VALUES ('11111114X', 'XXX', 'YYY', 3000)",
            "INSER INTO Club VALUES ('11111114X', 'XXX', 'YYY', 3000)",
        ]

        tle = """
            INSERT INTO Club
                SELECT CIF, MIN(Nombre) AS nombre, MAX(Sede) as sede, AVG(Num_socios) as Num_socios
                FROM (select '00000000X' AS CIF, 'a' as Nombre from dual connect by level <= 15000)
                     CROSS JOIN
                     (select 'b' as Sede, 56789 AS Num_Socios from dual connect by level <= 15000)
                GROUP BY CIF;"""

        oracle = OracleExecutor.get()
        problem = DiscriminantProblem(
            title_md="Test Discriminant",
            text_md="bla bla bla",
            create_sql=create,
            insert_sql=insert,
            collection=collection,
            author=None,
            incorrect_query=incorrect_query,
            correct_query=correct_query,
            solution=accepted,
        )
        problem.clean()  # Needed to compute extra HTML fields and solutions
        problem.save()

        # Time-limit
        self.assert_executor_exception(lambda: problem.judge(tle, oracle), OracleStatusCode.TLE_USER_CODE)

        # Error when inserting syntactically invalid user rows
        for code in runtime_error:
            with self.assertRaises(ExecutorException) as ctx:
                problem.judge(code, oracle)
            self.assertEqual(ctx.exception.error_code, OracleStatusCode.EXECUTE_USER_CODE)

        # Correct solution
        self.assertEqual(problem.judge(accepted, oracle)[0], VerdictCode.AC)

        # Incorrect solution
        self.assertEqual(problem.judge(wrong_answer, oracle)[0], VerdictCode.WA)

    def test_table_with_date(self):
        """Check that DATEs are correctly stored and retrived from the DB, and comparing them to a new obtained
        value works as expected"""
        collection = Collection()
        collection.save()
        create = "CREATE TABLE test (day DATE);"
        insert = "INSERT INTO test VALUES (TO_DATE('2003/07/09', 'YYYY/MM/DD'))"
        solution = "SELECT * FROM test"
        select_problem = SelectProblem(
            title_md="Dates",
            text_md="Example with dates",
            create_sql=create,
            insert_sql=insert,
            collection=collection,
            solution=solution,
        )
        select_problem.clean()
        select_problem.save()
        oracle = OracleExecutor.get()
        verdict, _ = select_problem.judge(solution, oracle)
        self.assertEqual(verdict, VerdictCode.AC)
        verdict, _ = select_problem.judge("SELECT TO_DATE('2003/07/09', 'YYYY/MM/DD') AS day FROM dual", oracle)
        self.assertEqual(verdict, VerdictCode.AC)

    def test_dangling_users(self):
        """Removes manually created dangling users with an open connection, even if one of them cannot be removed"""
        oracle = OracleExecutor.get()
        with oracle.connection_pool.acquire() as gestor:
            users = [oracle.create_user(gestor) for _ in range(3)]
        connections = [oracle.create_connection(user, passwd) for user, passwd in users]
        time.sleep(2)
        self.assertGreaterEqual(oracle.get_number_dangling_users(age_seconds=1), 3)

        failed = users[0][0].upper()
        original_drop = oracle.drop_user

        def drop_user(user, gestor):
            if user == failed:
                raise oracledb.DatabaseError("Simulated error")
            original_drop(user, gestor)

        with patch.object(oracle, "drop_user", drop_user):
            oracle.remove_dangling_users(age_seconds=1)
        self.assertEqual(oracle.get_number_dangling_users(age_seconds=1), 1)
        oracle.remove_dangling_users(age_seconds=1)
        self.assertEqual(oracle.get_number_dangling_users(age_seconds=1), 0)
        for connection in connections:
            with self.assertRaises(oracledb.Error):  # The session was killed
                connection.ping()

    def test_drop_user_error(self):
        """If the temporary user cannot be dropped, the result is valid and the abandoned users are cleaned"""
        oracle = OracleExecutor.get()
        cleaned = threading.Event()
        with (
            patch.object(oracle, "drop_user", side_effect=oracledb.DatabaseError("Simulated error")),
            patch.object(oracle, "remove_dangling_users", side_effect=lambda _: cleaned.set()),
        ):
            result = oracle.execute_select_test(("", ""), "SELECT 1 AS n FROM dual")
            self.assertTrue(cleaned.wait(5))
        self.assertEqual(result["result"]["rows"], [[1]])
        oracle.remove_dangling_users(age_seconds=-1)

    def test_user_quota(self):
        """A submission cannot fill the disk of Oracle"""
        dml = "CREATE TABLE big AS SELECT RPAD('x', 4000, 'x') AS x FROM dual CONNECT BY level <= 1000"
        execute = OracleExecutor.get().execute_dml_test
        self.assertEqual(len(execute(("", ""), dml + " AND level <= 10")["post"]["BIG"]["rows"]), 10)
        with patch.dict(os.environ, {"ORACLE_USER_QUOTA_MB": "1"}), self.assertRaises(ExecutorException) as ctx:
            execute(("", ""), dml)
        self.assertEqual(ctx.exception.error_code, OracleStatusCode.EXECUTE_USER_CODE)
        self.assertIn("ORA-01536", ctx.exception.message)

    def test_pos_from_offset(self):
        """Test the extraction of line-col from offset"""
        code = """SELECT cif, sede
FROM club
WHERE num_socios > 0
      AND num_socios < 10;"""
        self.assertEqual(line_col_from_offset(code, 0), (0, 0))
        self.assertEqual(line_col_from_offset(code, 12), (0, 12))
        self.assertEqual(line_col_from_offset(code, 16), (0, 16))
        self.assertEqual(line_col_from_offset(code, 22), (1, 5))
        self.assertEqual(line_col_from_offset(code, 27), (2, 0))
        self.assertEqual(line_col_from_offset(code, 33), (2, 6))
        self.assertEqual(line_col_from_offset(code, 71), (3, 23))

    def test_invalid_insert_all(self):
        """Throws ValueError when generating a SELECT ALL statement if the insert SQL
        code contains something different from INSERT"""
        inserts = [
            "INSERT INTO tabla VALUES (1, 2, 3);\nCOMMIT;\nINSERT INTO tabla VALUES (1, 2, 3);",
            "COMMIT;\nINSERT INTO tabla VALUES (1, 2, 3);\nINSERT INTO tabla VALUES (1, 2, 3);",
            "INSERT INTO tabla VALUES (1, 2, 3);\nINSERT INTO tabla VALUES (1, 2, 3);\nCOMMIT;",
            "INSERT INTO tabla VALUES (1, 2, 3);\nSELECT * FROM tabla;",
            "INSERT INTO tabla VALUES (1, 2, 3);\nCREATE TABLE tabla(id INTEGER);",
            "INSERT INTO tabla VALUES (1, 2, 3);\nsomething is very bad",
            "something is very bad INSERT; INTO tabla VALUES (1,2);",
        ]
        for insert in inserts:
            with self.assertRaises(ValueError):
                create_insert_all(insert)
