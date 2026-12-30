"""
Unit tests for the submits
"""

import os

import psycopg
from django.conf import settings
from django.core.exceptions import ValidationError
from django.test import Client, TestCase
from django.urls import reverse

from judge.models import (
    DiscriminantProblem,
    FunctionProblem,
    NumSolvedTypeAchievementDefinition,
    NumSubmissionsProblemsAchievementDefinition,
    ObtainedAchievement,
    ProcProblem,
    SelectProblem,
    TriggerProblem,
)
from judge.oracle_driver import OracleExecutor
from judge.tests.test_common import (
    TestPaths,
    create_collection,
    create_discriminant_problem,
    create_dml_problem,
    create_select_problem,
    create_user,
)
from judge.types import ProblemType, VerdictCode


class SubmitTest(TestCase):
    """Tests for Submits"""

    def test_compile_error(self):
        """Submitting code for a function/procedure/trigger with a compile error does resturn a
        OracleStatusCode.COMPILATION_ERROR"""
        curr_path = os.path.dirname(__file__)
        zip_function_path = os.path.join(curr_path, TestPaths.ZIP_FOLDER, TestPaths.FUNCTION_OK)
        zip_proc_path = os.path.join(curr_path, TestPaths.ZIP_FOLDER, TestPaths.PROC_OK)
        zip_trigger_path = os.path.join(curr_path, TestPaths.ZIP_FOLDER, TestPaths.TRIGGER_OK)

        client = Client()
        collection = create_collection("Colleccion de prueba AAA")
        user = create_user("54522", "antonio")
        client.login(username="antonio", password="54522")  # nosec B106

        function_problem = FunctionProblem(zipfile=zip_function_path, collection=collection, author=user)
        proc_problem = ProcProblem(zipfile=zip_proc_path, collection=collection, author=user)
        trigger_problem = TriggerProblem(zipfile=zip_trigger_path, collection=collection, author=user)

        funct_compile_error = """
                            CREATE OR REPLACE FUNCTION golesLocal(resultado VARCHAR2) RETURN NUMBER IS
                              posGuion NUMBER;
                              golesStr VARCHAR2(3);
                            BEGIN
                              posGuion := INSTR(resultado, '-') -- Missing ';'
                              golesStr := SUBSTR(resultado, 0, posGuion - 1);
                              RETURN TO_NUMBER(golesStr); 
                            END;"""
        proc_compile_error = """
            CREATE OR REPLACE PROCEDURE actualiza_socios(club_cif CHAR) IS
                CURSOR cr_partidos IS SELECT CL.Nombre AS ClubL, CV.Nombre AS ClubV, COUNT(*) AS NAsistentes
                                      FROM Enfrenta JOIN Asiste USING(CIF_local, CIF_visitante)
                                           JOIN Club CL ON CL.CIF = CIF_Local
                                           JOIN Club CV ON CV.CIF = CIF_visitante
                                      WHERE CIF_local = club_cif OR CIF_visitante = club_cif
                                      GROUP BY CIF_local, CIF_visitante, CL.Nombre, CV.Nombre;
                incrPartido NUMBER;
                incrTotal NUMBER := 0;
                nPartido NUMBER := 1;
                nombreClub VARCHAR2(200);
            BEGIN
                SELECT Nombre 
                INTO nombreClub
                FROM Club
                WHERE CIF = club_cif;

                FOR partido IN cr_partidos LOOP
                  IF partido.NAsistentes > 3 THEN
                    incrPartido := 100;
                  ELSIF partido.NAsistentes > 1 -- Missing 'THEN'
                    incrPartido := 10;
                  ELSE 
                    incrPartido := 0;
                  END IF;
                  incrTotal := incrTotal + incrPartido;
                  nPartido := nPartido + 1;
                END LOOP;

                UPDATE Club
                SET Num_Socios = Num_Socios + incrTotal
                WHERE CIF = club_cif;
            END;"""

        trigger_compile_error = """
                                CREATE OR REPLACE TRIGGER DispCantidadFinanciacion
                                BEFORE INSERT OR UPDATE
                                ON Financia FOR EACH ROW
                                DECLARE
                                  numJug NUMBER;
                                BEGIN
                                  SELECT COUNT(*) INTO numJug
                                  FROM Jugador
                                  WHERE CIF = :NEW.CIF_C;

                                  IF numJug >= 2 THEN
                                    :NEW.Cantidad := :NEW.Cantidad  1.25; -- Missing operator
                                  END IF;
                                END;"""

        for problem, code in [
            (function_problem, funct_compile_error),
            (proc_problem, proc_compile_error),
            (trigger_problem, trigger_compile_error),
        ]:
            problem.clean()
            problem.save()
            submit_url = reverse("judge:submit", args=[problem.pk])
            response = client.post(submit_url, {"code": code}, follow=True)
            self.assertEqual(response.json()["verdict"], VerdictCode.WA)
            self.assertIn("error", response.json()["feedback"])
            self.assertIn("compil", response.json()["feedback"])

    def test_plsql_correct(self):
        """Accepted submissions to function/procedure/trigger problem"""

        curr_path = os.path.dirname(__file__)
        zip_function_path = os.path.join(curr_path, TestPaths.ZIP_FOLDER, TestPaths.FUNCTION_OK)
        zip_proc_path = os.path.join(curr_path, TestPaths.ZIP_FOLDER, TestPaths.PROC_OK)
        zip_trigger_path = os.path.join(curr_path, TestPaths.ZIP_FOLDER, TestPaths.TRIGGER_OK)

        client = Client()
        collection = create_collection("Colleccion de prueba AAA")
        user = create_user("54522", "antonio")
        client.login(username="antonio", password="54522")  # nosec B106

        function_problem = FunctionProblem(zipfile=zip_function_path, collection=collection, author=user)
        proc_problem = ProcProblem(zipfile=zip_proc_path, collection=collection, author=user)
        trigger_problem = TriggerProblem(zipfile=zip_trigger_path, collection=collection, author=user)

        for problem in [function_problem, proc_problem, trigger_problem]:
            problem.clean()
            problem.save()
            submit_url = reverse("judge:submit", args=[problem.pk])
            response = client.post(submit_url, {"code": problem.solution}, follow=True)
            self.assertEqual(response.json()["verdict"], VerdictCode.AC)

    def test_validation_error(self):
        """Test messages obtained in submission that do not contain the correct number of statements"""
        client = Client()
        collection = create_collection("Colleccion de prueba XYZ")
        select_problem = create_select_problem(collection, "SelectProblem ABC DEF")
        dml_problem = create_dml_problem(collection, "DML Problem")
        create_user("5555", "pepe")
        client.login(username="pepe", password="5555")  # nosec B106

        submit_url_select = reverse("judge:submit", args=[select_problem.pk])
        submit_url_dml = reverse("judge:submit", args=[dml_problem.pk])

        # JSON with VE and correct message for one SQL
        response = client.post(
            submit_url_select,
            {"code": f"{select_problem.solution}; {select_problem.solution}"},
            follow=True,
        )
        self.assertEqual(response.json()["verdict"], VerdictCode.VE)
        self.assertIn("exactamente 1 sentencia SQL", response.json()["message"])

        # JSON with VE and correct message for 1--3 SQL
        stmt = "INSERT INTO test VALUES (25);"
        response = client.post(submit_url_dml, {"code": stmt}, follow=True)
        self.assertEqual(response.json()["verdict"], VerdictCode.VE)
        self.assertIn("entre 2 y 3 sentencias SQL", response.json()["message"])

        stmt = (
            "INSERT INTO test VALUES (25); INSERT INTO test VALUES (50); INSERT INTO test VALUES (75);"
            "INSERT INTO test VALUES (100);"
        )
        response = client.post(submit_url_dml, {"code": stmt}, follow=True)
        self.assertEqual(response.json()["verdict"], VerdictCode.VE)
        self.assertIn("entre 2 y 3 sentencias SQL", response.json()["message"])

        # JSON with VE and correct message for less than 10 characters
        stmt = "holis"
        response = client.post(submit_url_dml, {"code": stmt}, follow=True)
        self.assertEqual(response.json()["verdict"], VerdictCode.VE)

    def test_select_no_output(self):
        """Test that SQL statements that produce no results generate WA in a SELECT problem because
        the schema is different"""
        client = Client()
        collection = create_collection("Colleccion de prueba XYZ")
        select_problem = create_select_problem(collection, "SelectProblem ABC DEF")
        create_user("5555", "pepe")
        client.login(username="pepe", password="5555")  # nosec B106
        stmts = [
            "CREATE VIEW my_test(n) AS SELECT n FROM test;",
            "INSERT INTO test VALUES (89547);",
        ]
        submit_url_select = reverse("judge:submit", args=[select_problem.pk])

        for stmt in stmts:
            response = client.post(submit_url_select, {"code": stmt}, follow=True)
            self.assertEqual(response.json()["verdict"], VerdictCode.WA)
            self.assertIn("Generado por tu código SQL: 0 columnas", response.json()["feedback"])

    def test_discriminant_solution(self):
        """The solution of a discriminant problem is required and must be correct"""
        problem = create_discriminant_problem(False, create_collection("Colleccion de prueba XYZ"))
        problem.clean()
        problem.solution = "  "
        with self.assertRaisesMessage(ValidationError, "The solution is required"):
            problem.clean()
        problem.solution = "INSERT INTO test_table_1 VALUES (2021);"
        with self.assertRaisesMessage(ValidationError, "The solution does not produce different results"):
            problem.clean()
        problem.solution = "INSERT INTO noexiste VALUES (2021);"
        with self.assertRaisesMessage(ValidationError, "ORA-00942"):
            problem.clean()

    def test_discriminant_more_or_fewer_rows(self):
        """An INSERT is correct if the incorrect query returns more rows than the correct one, and also if it returns
        fewer rows"""
        oracle = OracleExecutor.get()
        all_clubs = "SELECT name FROM club LEFT JOIN player ON club.id = player.club"
        with_players = "SELECT name FROM club JOIN player ON club.id = player.club"
        for correct, incorrect in ((with_players, all_clubs), (all_clubs, with_players)):
            for check_order in (False, True):
                with self.subTest(incorrect=incorrect, check_order=check_order):
                    problem = DiscriminantProblem(
                        title_md="Clubs",
                        create_sql="CREATE TABLE club (id INT, name VARCHAR(9)); CREATE TABLE player (club INT);",
                        insert_sql="INSERT INTO club VALUES (1, 'A'); INSERT INTO player VALUES (1);",
                        correct_query=correct,
                        incorrect_query=incorrect,
                        check_order=check_order,
                    )
                    # A club without players
                    verdict, _ = problem.judge("INSERT INTO club VALUES (2, 'B')", oracle)
                    self.assertEqual(verdict, VerdictCode.AC)
                    # Both queries return the same rows
                    verdict, _ = problem.judge("INSERT INTO player VALUES (1)", oracle)
                    self.assertEqual(verdict, VerdictCode.WA)

    def test_discriminant_problem(self):
        """Test for the view of a discriminant problem"""
        client = Client()
        collection = create_collection("Colleccion de prueba XYZ")
        create_user("contra", "moragues")
        client.login(username="moragues", password="contra")  # nosec B106
        disc_problem = create_discriminant_problem(False, collection)
        submit_discriminant_url = reverse("judge:submit", args=[disc_problem.pk])

        # Checks that invalid INSERTs are mappet to RE
        response = client.post(submit_discriminant_url, {"code": "INSERT INTO test_table_1 VALUES (a);"}, follow=True)
        self.assertEqual(response.json()["verdict"], VerdictCode.RE)
        response = client.post(submit_discriminant_url, {"code": "INSERT INTO test_table_1 VALUES ()"}, follow=True)
        self.assertEqual(response.json()["verdict"], VerdictCode.RE)
        response = client.post(submit_discriminant_url, {"code": "INSERT merienda;"}, follow=True)
        self.assertEqual(response.json()["verdict"], VerdictCode.RE)

        # Check a correct answer and an incorrect
        response = client.post(submit_discriminant_url, {"code": "INSERT INTO test_table_1 VALUES (500)"}, follow=True)
        self.assertEqual(response.json()["verdict"], VerdictCode.AC)
        response = client.post(submit_discriminant_url, {"code": "INSERT INTO test_table_1 VALUES (2021)"}, follow=True)
        self.assertEqual(response.json()["verdict"], VerdictCode.WA)

        problem_url = reverse("judge:problem", args=[disc_problem.pk])
        response = client.get(problem_url, follow=True)
        self.assertIn("Consulta SQL errónea a depurar", response.content.decode("utf-8"))
        disc_problem = create_discriminant_problem(True, collection)
        submit_discriminant_url = reverse("judge:submit", args=[disc_problem.pk])
        response = client.post(
            submit_discriminant_url,
            {"code": "INSERT INTO test_table_1 VALUES (2000, 1990)"},
            follow=True,
        )
        self.assertEqual(response.json()["verdict"], VerdictCode.AC)
        response = client.post(
            submit_discriminant_url,
            {"code": "INSERT INTO test_table_1 VALUES (2000, 2000)"},
            follow=True,
        )
        self.assertEqual(response.json()["verdict"], VerdictCode.WA)
        response = client.post(
            submit_discriminant_url,
            {"code": "INSERT INTO test_table VALUES (2000, 2000)"},
            follow=True,
        )
        self.assertEqual(response.json()["verdict"], VerdictCode.RE)
        self.assertEqual(disc_problem.problem_type(), ProblemType.DISC)

    def test_achievements_submit(self):
        """Test to show correct message when obtain an achievement"""
        client = Client()
        collection = create_collection("Colleccion de prueba XYZ")
        select_problem = create_select_problem(collection, "SelectProblem ABC DEF")
        user = create_user("5555", "tamara")
        ach_submission = NumSubmissionsProblemsAchievementDefinition(
            name={"es": "Un envio"},
            description={"es": "Envia una solucion para un problema"},
            num_problems=1,
            num_submissions=1,
        )
        ach_submission.save()
        ach_submissions = NumSubmissionsProblemsAchievementDefinition(
            name={"es": "Tres envios"},
            description={"es": "Envia tres soluciones de un problema"},
            num_problems=1,
            num_submissions=3,
        )
        ach_submissions.save()
        ach_type = NumSolvedTypeAchievementDefinition(
            name={"es": "Es select"},
            description={"es": "Resuelve un problema SELECT"},
            num_problems=1,
            problem_type=ProblemType.SELECT.name,
        )
        client.login(username="tamara", password="5555")  # nosec B106
        submit_select_url = reverse("judge:submit", args=[select_problem.pk])

        # The user submits one solution and obtains the first achievement
        response = client.post(submit_select_url, {"code": "MAL"}, follow=True)  # Validation Error, too short
        obtained_achieve = ObtainedAchievement.objects.filter(user=user)
        self.assertIn(obtained_achieve[0].achievement_definition.name["es"], response.json()["achievements"])

        # The user submits a new solution and does not receive any achievement
        response = client.post(submit_select_url, {"code": "MAL"}, follow=True)  # Validation Error, too short
        self.assertNotIn("achievements", response.json())

        # The user makes another submission and obtain two achievements
        ach_type.save()
        curr_path = os.path.dirname(__file__)
        zip_select_path = os.path.join(curr_path, TestPaths.ZIP_FOLDER, TestPaths.SELECT_OK)
        collection = create_collection("Coleccion 1")
        select = SelectProblem(zipfile=zip_select_path, collection=collection)
        select.clean()
        select.save()
        submit_url = reverse("judge:submit", args=[select.pk])
        response = client.post(submit_url, {"code": select.solution}, follow=True)
        obtained_achieve = ObtainedAchievement.objects.filter(user=user)
        self.assertIn(obtained_achieve[1].achievement_definition.name["es"], response.json()["achievements"])
        self.assertIn(obtained_achieve[2].achievement_definition.name["es"], response.json()["achievements"])

        # The user submits a new solution and does not receive any achievement
        response = client.post(submit_select_url, {"code": "MAL"}, follow=True)  # Validation Error, too short
        self.assertNotIn("achievements", response.json())

    def test_submit_rejects_concurrent_submission_with_429(self):
        """A submission from a user that already has another one in flight must be rejected
        with HTTP 429 instead of piling another sandboxed Oracle user onto the shared
        admin-connection pool. 'In flight' is simulated by holding the same Postgres advisory
        lock the view uses, from a genuinely separate DB session (Django's test Client reuses
        the same connection/transaction as the test itself, so the lock must be taken from an
        independent psycopg connection to actually behave like a concurrent request)"""
        client = Client()
        collection = create_collection("Colleccion de prueba concurrencia")
        select_problem = create_select_problem(collection, "SelectProblem concurrencia")
        user = create_user("5555", "concurrente")
        client.login(username="concurrente", password="5555")  # nosec B106
        submit_url = reverse("judge:submit", args=[select_problem.pk])

        db_settings = settings.DATABASES["default"]
        other_session = psycopg.connect(
            dbname=db_settings["NAME"],
            user=db_settings["USER"],
            password=db_settings["PASSWORD"],
            host=db_settings["HOST"],
            port=db_settings["PORT"],
        )
        try:
            with other_session.cursor() as cursor:
                cursor.execute("SELECT pg_try_advisory_lock(%s)", [user.pk])

            response = client.post(submit_url, {"code": select_problem.solution})
            self.assertEqual(response.status_code, 429)
        finally:
            with other_session.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_unlock(%s)", [user.pk])
            other_session.close()

        # Once the other session releases the lock, a normal submission succeeds again
        response = client.post(submit_url, {"code": select_problem.solution}, follow=True)
        self.assertEqual(response.json()["verdict"], VerdictCode.AC)

    def test_des_errors_only_if_oracle_fails(self):
        """DES errors are not shown if Oracle accepts the code (AC, WA), but they are shown if it fails (RE).
        DES is case-sensitive, so it does not find the table TEST"""
        client = Client()
        collection = create_collection("Colleccion de prueba XYZ")
        select_url = reverse("judge:submit", args=[create_select_problem(collection, "Select").pk])
        dml_url = reverse("judge:submit", args=[create_dml_problem(collection, "DML").pk])
        create_user("5555", "pepe")
        client.login(username="pepe", password="5555")  # nosec B106

        for url, code, verdict in [
            (select_url, "SELECT N FROM TEST", VerdictCode.AC),
            (select_url, "SELECT N FROM TEST WHERE N = 0", VerdictCode.WA),
            (dml_url, "INSERT INTO TEST VALUES (3); INSERT INTO TEST VALUES (4)", VerdictCode.WA),
        ]:
            data = client.post(url, {"code": code}, follow=True).json()
            self.assertEqual(data["verdict"], verdict)
            self.assertEqual(data["des"], "")

        # Warnings are shown even if Oracle accepts the code
        data = client.post(select_url, {"code": "SELECT n FROM test GROUP BY n"}, follow=True).json()
        self.assertEqual(data["verdict"], VerdictCode.AC)
        self.assertIn("GROUP BY can be replaced by DISTINCT", data["des"])

        # Errors are shown if Oracle rejects the code
        data = client.post(select_url, {"code": "SELECT nope FROM test"}, follow=True).json()
        self.assertEqual(data["verdict"], VerdictCode.RE)
        self.assertIn("Unknown column", data["des"])

        # Syntax errors include the position where DES has found them
        data = client.post(select_url, {"code": "SELECT n FROM test WHERE n == 1"}, follow=True).json()
        self.assertEqual(data["verdict"], VerdictCode.RE)
        self.assertIn("^^^", data["des"])
