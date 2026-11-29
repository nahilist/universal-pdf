from app.core.config import Settings
from app.core.exceptions import PDFInvalidError, TranslationFailedError
from unittest.mock import patch

from app.translation.engine import TranslationEngine


def test_settings_default() -> None:
    settings = Settings()
    assert settings.app_name == "LinguaFlow API"
    assert settings.max_pages == 200


def test_custom_exceptions() -> None:
    exc = PDFInvalidError()
    assert exc.status_code == 400
    assert exc.error_code == "PDF_INVALID"

    exc_trans = TranslationFailedError("Custom error message")
    assert exc_trans.status_code == 500
    assert exc_trans.message == "Custom error message"


def test_translation_engine() -> None:
    engine = TranslationEngine()
    langs = engine.get_supported_languages()
    assert len(langs) > 0
    with patch("app.core.config.settings.translation_provider", "google"):
        with patch.object(engine, "_translate_google_client", return_value="नमस्ते"):
            res = engine.translate_text("Hello", "en", "hi")
        assert res == "नमस्ते"


def test_language_normalization() -> None:
    from app.translation.engine import normalize_language_code

    assert normalize_language_code("zh") == "zh-CN"
    assert normalize_language_code("ZH") == "zh-CN"
    assert normalize_language_code("he") == "iw"
    assert normalize_language_code("es") == "es"


def test_mock_translation_provider() -> None:
    engine = TranslationEngine()
    with patch("app.core.config.settings.translation_provider", "mock"):
        res = engine.translate_text("Test phrase", "en", "es")
        assert res == "[ES] Test phrase"


def test_safe_small_page_translation() -> None:
    import pymupdf

    engine = TranslationEngine()
    doc = pymupdf.open()
    page = doc.new_page(width=50, height=50)
    page.insert_text((5, 20), "Small")
    pdf_bytes = doc.tobytes()
    doc.close()

    with patch("app.core.config.settings.translation_provider", "mock"):
        result = engine.translate_pdf(pdf_bytes, "en", "es")
    assert isinstance(result, bytes)
    assert len(result) > 0


def test_mymemory_translation_provider() -> None:
    engine = TranslationEngine()
    with patch("app.core.config.settings.translation_provider", "mymemory"):
        with patch.object(engine, "_translate_google_client", return_value=None):
            with patch(
                "app.translation.engine.MyMemoryTranslator.translate",
                return_value="नमस्ते",
            ):
                res = engine.translate_text("Hello", "en", "hi")
            assert res == "नमस्ते"


def test_120_page_pdf_completes_and_reports_progress() -> None:
    import pymupdf

    engine = TranslationEngine()
    document = pymupdf.open()
    for page_number in range(120):
        page = document.new_page()
        page.insert_text(
            (72, 72), f"Page {page_number + 1} contains translatable text."
        )
    source_pdf = document.tobytes()
    document.close()
    progress: list[int] = []

    with patch("app.core.config.settings.translation_provider", "mock"):
        translated_pdf = engine.translate_pdf(source_pdf, "en", "es", progress.append)

    result = pymupdf.open(stream=translated_pdf, filetype="pdf")
    try:
        assert len(result) == 120
    finally:
        result.close()
    assert progress
    assert progress == sorted(progress)
    assert progress[-1] == 95


def test_translation_retries_a_transient_failure() -> None:
    engine = TranslationEngine()
    failure = TranslationFailedError("temporary provider failure")

    with patch.object(
        engine, "translate_text", side_effect=[failure, "translated"]
    ) as translate:
        with patch.object(engine, "_sleep_before_retry") as sleep:
            result = engine._translate_with_retries("hello", "en", "es")

    assert result == "translated"
    assert translate.call_count == 2
    sleep.assert_called_once_with(0)


def test_completed_job_survives_service_restart(tmp_path: object) -> None:
    import time
    from pathlib import Path

    from app.api.v1.files import uploaded_files
    from app.schemas.job import JobCreate, JobStatus
    from app.services.job_service import JobService

    storage = Path(str(tmp_path)) / "jobs"
    uploaded_files["durable-upload"] = b"source-pdf"
    request = JobCreate(
        file_id="durable-upload",
        filename="book.pdf",
        source_language="en",
        target_language="es",
    )

    with patch("app.services.job_service.settings.job_storage_dir", str(storage)):
        first_service = JobService()
        with patch(
            "app.translation.engine.translation_engine.translate_pdf",
            return_value=b"translated-pdf",
        ):
            job = first_service.create_job(request)
            deadline = time.monotonic() + 5
            while first_service.get_job(job.id).status != JobStatus.COMPLETED:
                assert time.monotonic() < deadline
                time.sleep(0.01)
        first_service._executor.shutdown(wait=True)

        recovered_service = JobService()
        try:
            assert recovered_service.get_job(job.id).status == JobStatus.COMPLETED
            assert recovered_service.get_translated_file(job.id) == b"translated-pdf"
        finally:
            recovered_service._executor.shutdown(wait=True)


def test_google_fallback_to_mymemory() -> None:
    engine = TranslationEngine()
    with patch("app.core.config.settings.translation_provider", "google"):
        with patch.object(engine, "_translate_google_client", return_value=None):
            with patch(
                "app.translation.engine.MyMemoryTranslator.translate",
                return_value="Fallback नमस्ते",
            ):
                res = engine.translate_text("Hello", "en", "hi")
            assert res == "Fallback नमस्ते"
