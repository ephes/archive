from contextlib import contextmanager, nullcontext
from io import StringIO
from unittest.mock import Mock

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import OperationalError, connection, transaction
from django.urls import reverse

from archive.models import Item

pytestmark = pytest.mark.django_db


def item_rows():
    return list(Item.objects.order_by("pk").values())


def public_results(client, term):
    response = client.get(reverse("archive:search"), {"q": term})
    assert response.status_code == 200
    return [item.pk for item in response.context["results"]]


def test_rebuild_repairs_real_missing_and_stale_terms_twice(client):
    content = dict(
        title="Titlemarker",
        short_summary="Shortmarker",
        long_summary="Longmarker",
        notes="Notesmarker",
        transcript="Transcriptmarker",
    )
    public = Item.objects.create(original_url="https://example.test/public", **content)
    private = Item.objects.create(
        original_url="https://example.test/private", is_public=False, **content
    )
    before = item_rows()
    with connection.cursor() as cursor:
        # External-content FTS allows index-only mutations without touching Items.
        cursor.execute("INSERT INTO archive_item_fts(archive_item_fts) VALUES ('delete-all')")
        cursor.execute(
            "INSERT INTO archive_item_fts(rowid, title) VALUES (%s, %s)",
            [public.pk, "Obsoletemarker"],
        )
        cursor.execute(
            "INSERT INTO archive_item_fts(rowid, title) VALUES (%s, %s)",
            [private.pk, "Titlemarker Obsoleteprivate"],
        )
    assert public_results(client, "Titlemarker") == []
    assert public_results(client, "Obsoletemarker") == [public.pk]
    assert item_rows() == before

    for _ in range(2):
        stdout = StringIO()
        call_command("rebuild_search_index", stdout=stdout, no_color=True)
        assert stdout.getvalue() == "Rebuilt Archive search index for 2 items.\n"
        for term in content.values():
            assert public_results(client, term) == [public.pk]
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT rowid FROM archive_item_fts WHERE archive_item_fts MATCH %s",
                    [term],
                )
                assert {row[0] for row in cursor.fetchall()} == {public.pk, private.pk}
        assert public_results(client, "Obsoletemarker") == []
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT rowid FROM archive_item_fts WHERE archive_item_fts MATCH %s",
                ["Obsoleteprivate"],
            )
            assert cursor.fetchall() == []
        assert item_rows() == before


def test_rebuild_refuses_unsupported_backend_without_sql(monkeypatch):
    Item.objects.create(original_url="https://example.test/item", notes="Preserved")
    before = item_rows()
    stdout = StringIO()
    with monkeypatch.context() as patch:
        patch.setattr(connection, "vendor", "postgresql")
        cursor = Mock(side_effect=AssertionError("Unsupported backend must not open a cursor"))
        patch.setattr(connection, "cursor", cursor)
        with pytest.raises(CommandError, match="supports SQLite only"):
            call_command("rebuild_search_index", stdout=stdout)
        cursor.assert_not_called()
    assert stdout.getvalue() == ""
    assert item_rows() == before


def test_rebuild_refuses_missing_table_without_attempting_repair():
    Item.objects.create(original_url="https://example.test/item", notes="Preserved")
    before = item_rows()
    # pytest's transaction rolls this isolated schema change back after the test.
    with connection.cursor() as cursor:
        cursor.execute("DROP TABLE archive_item_fts")
    stdout = StringIO()
    statements = []

    def record(execute, sql, params, many, context):
        statements.append(sql)
        return execute(sql, params, many, context)

    with connection.execute_wrapper(record), pytest.raises(CommandError, match="Run migrations"):
        call_command("rebuild_search_index", stdout=stdout)
    assert statements
    assert not any("INSERT" in sql.upper() for sql in statements)
    assert stdout.getvalue() == ""
    assert item_rows() == before


def test_failed_rebuild_propagates_error_without_success_or_item_changes():
    Item.objects.create(original_url="https://example.test/item", transcript="Preserved transcript")
    before = item_rows()
    stdout = StringIO()
    attempted = []

    def fail_rebuild(execute, sql, params, many, context):
        if "INSERT INTO archive_item_fts" in sql:
            attempted.append(sql)
            raise OperationalError("synthetic rebuild failure")
        return execute(sql, params, many, context)

    with connection.execute_wrapper(fail_rebuild):
        with pytest.raises(OperationalError, match="synthetic rebuild failure"):
            call_command("rebuild_search_index", stdout=stdout)
    assert len(attempted) == 1
    assert stdout.getvalue() == ""
    assert item_rows() == before


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("operation", ["write", "flush"])
def test_rebuild_reports_completion_when_receipt_fails(client, operation):
    item = Item.objects.create(original_url="https://example.test/item", title="Repairmarker")
    with connection.cursor() as cursor:
        cursor.execute("INSERT INTO archive_item_fts(archive_item_fts) VALUES ('delete-all')")
    assert public_results(client, "Repairmarker") == []

    stdout = Mock(spec=StringIO)
    getattr(stdout, operation).side_effect = BrokenPipeError("synthetic receipt failure")
    with pytest.raises(CommandError, match=r"Rebuilt Archive.*committed.*output failed"):
        call_command("rebuild_search_index", stdout=stdout, no_color=True)

    assert connection.get_autocommit()
    assert public_results(client, "Repairmarker") == [item.pk]


@pytest.mark.django_db(transaction=True)
def test_rebuild_reports_pending_commit_when_receipt_fails_in_transaction(client):
    item = Item.objects.create(original_url="https://example.test/item", title="Pendingmarker")
    with connection.cursor() as cursor:
        cursor.execute("INSERT INTO archive_item_fts(archive_item_fts) VALUES ('delete-all')")
    assert public_results(client, "Pendingmarker") == []

    stdout = Mock(spec=StringIO)
    stdout.write.side_effect = BrokenPipeError("synthetic receipt failure")
    with pytest.raises(CommandError, match=r"pending caller commit.*output failed"):
        with transaction.atomic():
            call_command("rebuild_search_index", stdout=stdout, no_color=True)

    # The caller's transaction rolled back, so the rebuild did not commit.
    assert connection.get_autocommit()
    assert public_results(client, "Pendingmarker") == []
    call_command("rebuild_search_index", stdout=StringIO(), no_color=True)
    assert public_results(client, "Pendingmarker") == [item.pk]


@pytest.mark.parametrize("count,label", [(0, "items"), (1, "item"), (3, "items")])
def test_success_count_and_item_preservation(count, label):
    for index in range(count):
        Item.objects.create(original_url=f"https://example.test/{index}", title="Synthetic title")
    before = item_rows()
    stdout = StringIO()
    call_command("rebuild_search_index", stdout=stdout, no_color=True)
    assert stdout.getvalue() == f"Rebuilt Archive search index for {count} {label}.\n"
    assert item_rows() == before


@contextmanager
def failing_search_cursor_close(monkeypatch):
    cursor = connection.cursor()
    close = cursor.close

    def close_then_fail():
        close()
        raise OSError("synthetic cursor close failure")

    with monkeypatch.context() as patch:
        close_mock = Mock(side_effect=close_then_fail)
        patch.setattr(cursor, "close", close_mock, raising=False)
        patch.setattr(connection, "cursor", Mock(side_effect=[cursor]))
        yield
    close_mock.assert_called_once_with()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "caller_transaction, status",
    [(False, "Rebuild committed"), (True, "Rebuild pending caller commit")],
)
def test_rebuild_reports_outcome_when_cursor_close_fails(
    client, monkeypatch, caller_transaction, status
):
    item = Item.objects.create(original_url="https://example.test/item", title="Repairmarker")
    stdout = StringIO()
    with transaction.atomic() if caller_transaction else nullcontext():
        with connection.cursor() as cursor:
            cursor.execute("INSERT INTO archive_item_fts(archive_item_fts) VALUES ('delete-all')")
        assert public_results(client, "Repairmarker") == []

        with failing_search_cursor_close(monkeypatch):
            with pytest.raises(CommandError, match=rf"{status}.*[Cc]ursor close failed"):
                call_command("rebuild_search_index", stdout=stdout, no_color=True)
        assert public_results(client, "Repairmarker") == [item.pk]

    assert stdout.getvalue() == ""
    assert connection.get_autocommit()
    assert public_results(client, "Repairmarker") == [item.pk]


def test_rebuild_sql_failure_takes_precedence_over_cursor_close_error(monkeypatch):
    stdout = StringIO()

    def fail_rebuild(execute, sql, params, many, context):
        if "INSERT INTO archive_item_fts" in sql:
            raise OperationalError("synthetic rebuild failure")
        return execute(sql, params, many, context)

    with connection.execute_wrapper(fail_rebuild), failing_search_cursor_close(monkeypatch):
        with pytest.raises(OperationalError, match="synthetic rebuild failure"):
            call_command("rebuild_search_index", stdout=stdout, no_color=True)
    assert stdout.getvalue() == ""
