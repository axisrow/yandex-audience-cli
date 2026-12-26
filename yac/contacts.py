"""Локальная подготовка CRM-контактов для upload-csv-file."""

from __future__ import annotations

import csv
import re
import warnings
from itertools import islice
from pathlib import Path


class ConversionError(ValueError):
    """Сообщение без содержимого контактных строк."""


def normalize_phone(value) -> str:
    raw = str(value).strip()
    # Числовые ячейки и строковые выгрузки GetCourse. Не округляем через float.
    if re.fullmatch(r"\+?[0-9]+\.0+", raw):
        raw = raw.split(".")[0]
    digits = re.sub("[^0-9]", "", raw)
    if not raw.startswith("+"):
        if len(digits) == 11 and digits.startswith("8"):
            digits = "7" + digits[1:]
        elif len(digits) == 10 and digits.startswith("9"):
            digits = "7" + digits
    return digits if 11 <= len(digits) <= 15 else ""


def _csv_delimiter(stream, email_names, phone_names):
    # Запятые могут быть и в заголовках, и в каждой сумме. Проверяем поля
    # через тот же CSV-парсер, который затем прочитает весь файл.
    candidates = {}
    for delimiter in ",;\t":
        stream.seek(0)
        reader = csv.reader(stream, delimiter=delimiter, strict=True)
        try:
            header = [h.strip().casefold() for h in next(reader, ())]
            if email_names.isdisjoint(header):
                continue
            if len(header) == 1:
                return delimiter
            consistent = sum(len(row) == len(header) for row in islice(reader, 10))
        except csv.Error:
            continue
        candidates[delimiter] = (consistent, not phone_names.isdisjoint(header))
    if not candidates:
        raise ConversionError("Укажите однозначное имя колонки через --email-col.")
    best = max(candidates.values())
    if list(candidates.values()).count(best) > 1:
        raise ConversionError("Не удалось однозначно определить разделитель CSV.")
    return max(candidates, key=candidates.get)


def _rows(path: Path, email_names, phone_names):
    suffix = path.suffix.lower()
    if suffix == ".csv":
        with path.open(encoding="utf-8-sig", newline="") as stream:
            delimiter = _csv_delimiter(stream, email_names, phone_names)
            stream.seek(0)
            yield from csv.reader(stream, delimiter=delimiter, strict=True)
    elif suffix == ".xlsx":
        import openpyxl

        # Предупреждения парсера могут содержать значения ячеек с контактами.
        with warnings.catch_warnings():
            warnings.filterwarnings(
                "ignore", category=UserWarning, module=r"^openpyxl(\.|$)"
            )
            book = openpyxl.load_workbook(path, read_only=True, data_only=True)
            try:
                yield from book.worksheets[0].values
            finally:
                book.close()
    elif suffix == ".parquet":
        import pyarrow.parquet as pq

        with pq.ParquetFile(path) as file:
            yield file.schema_arrow.names
            for batch in file.iter_batches():
                yield from zip(*(col.to_pylist() for col in batch.columns))
    else:
        raise ConversionError("Поддерживаются только .csv, .xlsx и .parquet.")


def _column(headers, names, flag, required=True):
    matches = [i for i, name in enumerate(headers) if name in names]
    if not matches and not required:
        return None
    if len(matches) != 1:
        raise ConversionError(f"Укажите однозначное имя колонки через {flag}.")
    return matches[0]


def read_contacts(path: Path, email_col: str | None, phone_col: str | None):
    contacts = {}
    total = empty = invalid = duplicates = invalid_phone = 0
    email_names = (
        {email_col.strip().casefold()}
        if email_col is not None
        else {"email", "e-mail", "эл. почта", "эл.почта", "электронная почта", "почта"}
    )
    phone_names = (
        {phone_col.strip().casefold()}
        if phone_col is not None
        else {"phone", "телефон", "телефония", "номер телефона", "мобильный телефон"}
    )
    rows = _rows(path, email_names, phone_names)
    try:
        headers = [str(h).strip().casefold() for h in next(rows, ())]
        email_idx = _column(headers, email_names, "--email-col")
        phone_idx = _column(
            headers, phone_names, "--phone-col", required=phone_col is not None
        )
        if phone_idx == email_idx:
            raise ConversionError("Для email и телефона нужны разные колонки.")
        for row in rows:
            total += 1
            email = (
                str(row[email_idx] or "").strip().lower()
                if email_idx < len(row)
                else ""
            )
            if not email:
                empty += 1
            elif "@" not in email:
                invalid += 1
            elif email in contacts:
                duplicates += 1
            else:
                raw = (
                    row[phone_idx]
                    if phone_idx is not None and phone_idx < len(row)
                    else None
                )
                phone = normalize_phone(raw)
                if raw is not None and str(raw).strip() and not phone:
                    invalid_phone += 1
                contacts[email] = phone
    except ConversionError:
        raise
    except ImportError as exc:
        raise ConversionError(
            "Установите pip install 'yandex-audience-cli[convert]'."
        ) from exc
    except Exception as exc:
        # Парсеры могут включать персональные данные в текст ошибки.
        raise ConversionError(
            "Не удалось прочитать файл. Проверьте формат и кодировку."
        ) from exc
    finally:
        rows.close()

    return contacts, {
        "input": total,
        "empty_email": empty,
        "invalid_email": invalid,
        "duplicates": duplicates,
        "unique": len(contacts),
        "with_phone": sum(bool(phone) for phone in contacts.values()),
        "invalid_phone": invalid_phone,
    }


def write_contacts(path: Path, contacts: dict[str, str]) -> None:
    with path.open("x", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["email", "phone"])
        writer.writerows(contacts.items())
