import pytest
from django.core.cache import cache


@pytest.fixture(autouse=True)
def _fresh_cache():
    """Rate-limit counters live in the cache; start every test with a clean budget."""
    cache.clear()
    yield
    cache.clear()


@pytest.fixture(autouse=True)
def _own_media(settings, tmp_path):
    """Files a test uploads never land in the project's own media folder (a test may name its own)."""
    if str(settings.MEDIA_ROOT) == str(settings.BASE_DIR / "media"):
        settings.MEDIA_ROOT = tmp_path


@pytest.fixture(autouse=True)
def _storefront_open(settings):
    """Most tests build a bare store; the go-live gate has its own tests (test_store_gate.py)."""
    settings.STOREFRONT_GATE = False


@pytest.fixture(autouse=True)
def _storefront_on(settings):
    """The built-in online shop is off by default; its tests run with it on (off: test_no_storefront.py)."""
    settings.STOREFRONT_ENABLED = True


@pytest.fixture(autouse=True)
def _home_is_storefront(settings):
    """Storefront tests open "/"; the login-first home has its own tests (test_login_first.py)."""
    settings.HOME_IS_LOGIN = False


@pytest.fixture(autouse=True)
def _no_error_reports(settings):
    """Tests log errors on purpose; Galat sistem has its own tests (test_error_reports.py)."""
    settings.ERROR_REPORTS = False


# --- A row lock outside a transaction fails the test, as it fails in production -------------------------------
# Pages and workers run in autocommit, where ``select_for_update`` raises TransactionManagementError. Django's
# TestCase wraps every test in transactions of its own, which hid this twice (the invoice number on a marketplace
# import, "Tutup pesanan" on a sales order). Here a lock query that runs with no atomic block besides TestCase's
# raises the same error, so the service that forgot ``transaction.atomic`` is found by any test that reaches it.
from django.db import transaction as _transaction
from django.db.models.sql import compiler as _compiler
from django.test import testcases as _testcases

_TEST_ATOMICS = []  # TestCase's own atomic blocks (kept alive so their ids are never reused)
_enter_atomics = _testcases.TestCase._enter_atomics.__func__


def _record_test_atomics(cls):
    atomics = _enter_atomics(cls)
    _TEST_ATOMICS.extend(atomics.values())
    return atomics


_testcases.TestCase._enter_atomics = classmethod(_record_test_atomics)
_as_sql = _compiler.SQLCompiler.as_sql


def _as_sql_checking_locks(self, *args, **kwargs):
    if self.query.select_for_update:
        test_ids = {id(block) for block in _TEST_ATOMICS}
        if not [b for b in getattr(self.connection, "atomic_blocks", []) if id(b) not in test_ids]:
            raise _transaction.TransactionManagementError(
                "select_for_update outside a transaction: the page or worker runs in autocommit, so the service "
                "taking this lock needs transaction.atomic (tests/conftest.py).")
    return _as_sql(self, *args, **kwargs)


_compiler.SQLCompiler.as_sql = _as_sql_checking_locks


# --- The whole suite under row-level security ----------------------------------------------------------------------
# ``RLS_TEST=1 DATABASE_URL=postgresql://<superuser>@... pytest`` installs the policies in the test database and turns
# them on, so every page any test opens is also checked for work that reaches outside its company (apps/shops/rls.py).
@pytest.fixture(scope="session")
def django_db_setup(django_db_setup, django_db_blocker):
    import os
    if os.getenv("RLS_TEST") == "1":
        from apps.shops import rls
        with django_db_blocker.unblock():
            rls.enable()


@pytest.fixture(autouse=True)
def _row_security(settings):
    import os
    settings.RLS_ENABLED = os.getenv("RLS_TEST") == "1"
