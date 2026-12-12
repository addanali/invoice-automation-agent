# Invoice Automation Agent

This project will extract structured data from PDF invoices with an LLM, validate the results with code, route uncertain invoices to human review, and save approved invoices to a database.

- `app/` holds application code.
- `data/synthetic/` holds generated invoices and their expected values in `labels.json`.
- `data/real/` holds real or publicly available invoices with hand-written labels.
- `tests/` holds tests.
- `docs/` holds project documentation and evaluation results.

## Synthetic invoice extraction evaluation

Use the environment with `requirements.txt` installed and configure `GEMINI_API_KEY` in the root `.env` file. A live evaluation can make 100 Gemini generation requests, one for each readable PDF. Run this command from the project root.

```powershell
python -m scripts.evaluate_invoice_extraction --output evaluation_report.json
```

The evaluator validates all 100 labels and their matching PDF filenames before extraction. It processes files in filename order and uses the known layout to normalize dates. Save the report outside `data/synthetic/`. The report includes dataset hashes, the model name, scoring rules, per-field counts, per-invoice outcomes, and safe failure categories.

- **Per-field accuracy** is correct values divided by scored values for that field. Missing and incorrect values count in the denominator.
- **Overall field accuracy** combines the scored values across all eight fields. An invoice whose extraction fails contributes no scored values. Extraction coverage reports the share of all fixtures successfully extracted.
- **End-to-end field score** divides the number of correct field values by all 800 expected field slots, including slots from failed extractions. Rates with no denominator appear as JSON `null`. A configuration error stops the run and writes an incomplete report with the unattempted count and a `null` end-to-end score.

The evaluator scores the printed total, including intentionally incorrect totals. Money values must differ by less than `0.005` currency units. Line items count as one field per invoice and are matched one-to-one without regard to order. Explicit nulls count as correct where the label expects null. Blank strings count as missing.

The included hashes and scoring rules make runs comparable, although live model outputs can vary. This benchmark uses synthetic, text-based PDFs and supplies the correct layout for each invoice. Its scores do not establish real-world extraction accuracy or performance on scanned documents.
