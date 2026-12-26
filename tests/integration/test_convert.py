"""Локальная подготовка CRM и проверка multipart без сети."""

import csv
import inspect
import json
import subprocess
import sys

import httpx
import openpyxl
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
import respx
from typer.testing import CliRunner

from yac import app

pytestmark = pytest.mark.integration
# До Click 8.2 потоки по умолчанию объединялись, затем параметр убрали.
if "mix_stderr" in inspect.signature(CliRunner).parameters:
    runner = CliRunner(mix_stderr=False)
else:
    runner = CliRunner()


def convert(source, dest, *args):
    return runner.invoke(
        app,
        ["segments", "convert", str(source), "-o", str(dest), *args],
        env={"YANDEX_AUDIENCE_TOKEN": ""},
    )


@pytest.mark.parametrize("ext", ["csv", "xlsx", "parquet"])
def test_convert_formats(tmp_path, ext):
    src = tmp_path / f"contacts.{ext}"
    dest = tmp_path / "out.csv"
    headers = [" Эл. почта ", "Телефония"]
    rows = [
        [" A@X.TEST ", 79104564177.0],
        ["a@x.test", 89991234567.0],
        [None, None],
        ["invalid", None],
        ["я@x.test", 123.0],
        ["b@x.test", None],
    ]
    if ext == "csv":
        with src.open("w", encoding="utf-8-sig", newline="") as stream:
            csv.writer(stream, delimiter=";").writerows([headers, *rows])
    elif ext == "xlsx":
        book = openpyxl.Workbook()
        book.active.append(headers)
        for row in rows:
            book.active.append(row)
        book.save(src)
    else:
        pq.write_table(pa.table(dict(zip(headers, zip(*rows)))), src)

    result = convert(src, dest, "--min-records", "3")
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {
        "input": 6,
        "empty_email": 1,
        "invalid_email": 1,
        "duplicates": 1,
        "unique": 3,
        "with_phone": 1,
        "invalid_phone": 1,
    }
    assert (
        dest.read_text(encoding="utf-8")
        == "email,phone\na@x.test,79104564177\nя@x.test,\nb@x.test,\n"
    )


def test_overrides_and_phone_rules(tmp_path):
    src = tmp_path / "in.csv"
    dest = tmp_path / "out.csv"
    src.write_text(
        "login,number\na@x,8 (999) 123-45-67\nb@x,9991234567\n"
        "c@x,+44 1234567890\nd@x,123456789012345\ne@x,1234567890123456\n"
        "f@x,1234567890\n",
        encoding="utf-8",
    )
    args = ["--email-col", "login", "--phone-col", "number", "--min-records", "1"]
    assert convert(src, dest, *args).exit_code == 0
    assert dest.read_text(encoding="utf-8").splitlines() == [
        "email,phone",
        "a@x,79991234567",
        "b@x,79991234567",
        "c@x,441234567890",
        "d@x,123456789012345",
        "e@x,",
        "f@x,",
    ]
    assert convert(src, dest, *args).exit_code == 1
    assert convert(src, src, *args).exit_code == 1
    assert src.read_text(encoding="utf-8").startswith("login,number")


@respx.mock
def test_minimum_then_upload(tmp_path):
    src = tmp_path / "in.csv"
    dest = tmp_path / "out.csv"
    rows = "".join(f"{n}@x.test\n" for n in range(99))
    src.write_text("Email\n" + rows + "0@x.test\nbad\n", encoding="utf-8")
    result = convert(src, dest)
    assert result.exit_code == 1
    assert json.loads(result.stdout)["unique"] == 99
    assert not dest.exists()
    src.write_text("Email\n" + rows + "99@x.test\n", encoding="utf-8")
    assert convert(src, dest).exit_code == 0
    assert not respx.calls
    route = respx.post("https://stub.test/v1/management/segments/upload_csv_file").mock(
        return_value=httpx.Response(200, json={"segment": {"id": 2}})
    )
    result = runner.invoke(
        app,
        [
            "--token",
            "stub",
            "--base-url",
            "https://stub.test",
            "segments",
            "upload-csv-file",
            str(dest),
        ],
    )
    assert result.exit_code == 0, result.output
    assert dest.read_bytes() in route.calls.last.request.content


@pytest.mark.parametrize(
    "header,args",
    [
        ("name,phone", []),
        ("email,phone", ["--phone-col", "missing"]),
        ("Email,E-mail", []),
        ("email,phone", ["--phone-col", "email"]),
    ],
)
def test_bad_columns(tmp_path, header, args):
    src = tmp_path / "in.csv"
    dest = tmp_path / "out.csv"
    src.write_text(header + "\nprivate@example.test,123\n", encoding="utf-8")
    result = convert(src, dest, "--min-records", "0", *args)
    assert result.exit_code == 1
    assert "private" not in result.stdout + result.stderr
    assert not dest.exists()


def test_missing_extra(tmp_path, monkeypatch):

    monkeypatch.setitem(sys.modules, "openpyxl", None)
    src = tmp_path / "contacts.xlsx"
    src.touch()
    result = convert(src, tmp_path / "out.csv")
    assert result.exit_code == 1
    assert "yandex-audience-cli[convert]" in result.stderr


@pytest.mark.parametrize("ext", ["parquet", "xlsx", "json"])
def test_unreadable_input(tmp_path, ext):
    src = tmp_path / f"bad.{ext}"
    src.write_bytes(b"private@example.test")
    dest = tmp_path / "out.csv"
    result = convert(src, dest)
    assert result.exit_code == 1
    assert "private" not in result.stderr
    assert not dest.exists()


def test_explicit_international_prefix(tmp_path):
    src = tmp_path / "contacts.csv"
    dest = tmp_path / "out.csv"
    src.write_text(
        "email,phone\na@x,+81 3 1234 5678\nb@x,8 999 123 45 67\n",
        encoding="utf-8",
    )
    assert convert(src, dest, "--min-records", "2").exit_code == 0
    assert dest.read_text(encoding="utf-8").splitlines() == [
        "email,phone",
        "a@x,81312345678",
        "b@x,79991234567",
    ]


def test_xlsx_date_warning_does_not_expose_contacts(tmp_path):
    src = tmp_path / "contacts.xlsx"
    dest = tmp_path / "out.csv"
    book = openpyxl.Workbook()
    book.active.append(["Email", "Phone"])
    book.active.append(["private@example.test", 79104564177])
    book.active["B2"].number_format = "yyyy-mm-dd"
    book.save(src)

    # Отдельный процесс, чтобы pytest не перехватил предупреждения вместо stderr.
    result = subprocess.run(
        [
            sys.executable,
            "-W",
            "always",
            "-m",
            "yac",
            "segments",
            "convert",
            str(src),
            "-o",
            str(dest),
            "--min-records",
            "1",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    for stream in (result.stdout, result.stderr):
        assert "79104564177" not in stream
        assert "private@example.test" not in stream
    assert json.loads(result.stdout)["invalid_phone"] == 1


@pytest.mark.parametrize("delimiter", [",", ";", "\t"])
@pytest.mark.parametrize("amount", ["100", "100,50"])
@pytest.mark.parametrize("explicit", [False, True])
def test_csv_separator_with_punctuation(tmp_path, delimiter, amount, explicit):
    src = tmp_path / "sales.csv"
    dest = tmp_path / "out.csv"
    with src.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream, delimiter=delimiter)
        writer.writerow(["Email", "Телефон", "Сумма, руб."])
        for i in range(100):
            writer.writerow([f"{i}@x.test", "79104564177", amount])
    args = ["--email-col", "Email", "--phone-col", "Телефон"] if explicit else []
    result = convert(src, dest, *args)
    assert result.exit_code == 0, result.stderr
    assert dest.read_text(encoding="utf-8").splitlines() == [
        "email,phone",
        *[f"{i}@x.test,79104564177" for i in range(100)],
    ]


def test_csv_separator_checks_row_width(tmp_path):
    src = tmp_path / "contacts.csv"
    dest = tmp_path / "out.csv"
    # Оба разделителя дают колонку Email, но только один подходит для данных.
    src.write_text("Email;Имя,Email,Город\na@x;Иван\n", encoding="utf-8")
    result = convert(src, dest, "--min-records", "1")
    assert result.exit_code == 0, result.stderr
    assert dest.read_text(encoding="utf-8") == "email,phone\na@x,\n"


def test_ambiguous_csv_separator_is_rejected(tmp_path):
    src = tmp_path / "contacts.csv"
    dest = tmp_path / "out.csv"
    src.write_text("Email;Имя,Email,Город\na@x;Иван,b@x,Москва\n", encoding="utf-8")
    result = convert(src, dest, "--min-records", "1")
    assert result.exit_code == 1
    assert "разделитель" in result.stderr
    assert not dest.exists()
