# UTF-8 handling and older reports

## Cause and fix

An earlier SSE reader used `decode_unicode=True`. For a stream without a declared charset, Requests could choose Latin-1 and misread UTF-8 bytes, producing text such as `assemblÃ©e`. A simulated HTTP response reproduced the bug without calling Qwen.

The current client reassembles SSE lines as bytes and decodes each line once using strict UTF-8. It also decodes JSON responses and OCR output as UTF-8, reads and writes text files and snapshots in UTF-8, and serves downloads as `text/markdown; charset=utf-8`.

Invalid bytes in a stream or OCR output cause `invalid_stream_encoding` or `invalid_ocr_encoding`. The client rejects the invalid input without substituting characters.

The fix applies to text transport. PDF extraction, OCR and model generation can still introduce errors.

## Effect on existing analyses

Completed reports remain available for download in their original form, including any text that was misdecoded before the fix.

When an analysis resumes, the `text_transport_version` dependency prevents reuse of model outputs saved before the fix. Compatible extraction results remain reusable. The application archives a published report in `previous_reports/` when replacing it.

Resuming uses the saved prompts and budgets. To apply the current prompts or rerun a completed analysis, start a new analysis of the PDF.

## Verification

Run the following commands from the project root after installing the dependencies.

```bash
.venv/bin/python -m unittest discover -s tests -p test_encoding.py -v
node tests/test_polling.js
```

The tests cover French and other writing systems, UTF-8 characters split across network chunks, misleading charset declarations, notes, merges, SQLite, previews and downloads. They use a simulated model. Evaluating real Qwen output quality requires a separate run.

After [updating the container](migration-v2.md), analyze a small French PDF. Check accents, apostrophes, units and symbols such as `−2,5 °C` and `±0,2 %` in the preview and then in the downloaded Markdown.

## Older files with garbled text

A valid UTF-8 file can already contain misdecoded text. Changing its charset or resaving it as UTF-8 preserves the garbled characters.

The simplest solution is to reanalyze the original PDF. If you need to keep an existing report, save the original, edit a separate copy and review every correction. Leave active artifacts and their manifests intact.

The reversal `fragment.encode("latin-1").decode("utf-8")` applies only to a fragment that was actually misdecoded in this way. Limit it to affected fragments because characters such as `Ã`, `Â` or `â` can be legitimate. If bytes were lost or replaced with `�`, exact recovery may be impossible.
