"""
Copyright Enrique Martín <emartinm@ucm.es> 2026

Test runner of the project (setting TEST_RUNNER)
"""

from django.test.runner import DiscoverRunner
from django.test.utils import override_settings


class FastPasswordsRunner(DiscoverRunner):
    """Uses a fast password hasher: the real one is slow on purpose, and creating users and logging in would
    dominate the time of the tests"""

    fast_passwords = override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])

    def setup_test_environment(self, **kwargs):
        super().setup_test_environment(**kwargs)
        self.fast_passwords.enable()

    def teardown_test_environment(self, **kwargs):
        self.fast_passwords.disable()
        super().teardown_test_environment(**kwargs)
