# Invoice Automation Agent

## Goal
A system that receives invoices (PDF), reads them with an LLM, checks the
results with normal code, asks a human only when unsure, and saves approved
invoices to a database. Built to show reliable AI automation, with measured
accuracy.

## Pipeline
1. Receive: upload a PDF invoice
2. Read: extract the text from the PDF
3. Extract: LLM returns structured data (vendor, invoice number, date,
   line items, total, currency)
4. Validate: plain code checks (items add up to total, no missing fields,
   no duplicates). Retry once if the LLM output is malformed.
5. Review: uncertain or failed invoices go to a human to approve or reject
6. Save: approved invoices go into the database
7. Dashboard: processed count, human-review rate, accuracy, cost

## Tech stack
Python, FastAPI, Pydantic, LLM API, SQLite (PostgreSQL later),
Streamlit first (React dashboard later), Docker, GitHub Actions

## Data
- data/synthetic: generated invoices with answer files (labels.json)
- data/real: a small set of real or public invoices, labelled by hand
- README must state which are synthetic and which are real

## Evaluation
- Script compares extracted fields to labels.json and reports accuracy per field
- Re-run after every prompt change, and record results in docs/results.md
- Track average time and cost per invoice

## Working rules
- Build one small piece at a time, with a test for each
- Make minimal, targeted changes, and do not rewrite working files
- Do not add libraries without asking
- Commit after each working piece

## Milestones
- Week 1: data, extraction, validation, evaluation script
- Week 2: API, review step, database
- Week 3: dashboard, logging, cost tracking
- Week 4: Docker, tests, deployment, README, demo video