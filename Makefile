# Developer & CI task runner.
# Windows note: `make` ships with Git-for-Windows/WSL; otherwise run the
# raw commands below directly in PowerShell.

PYTHON ?= python

.PHONY: help install dev test test-js lint types check eval-nl clean

help:
	@echo "install  - install pinned dependencies into the active env"
	@echo "dev      - run the development server (python app.py)"
	@echo "test     - run the full pytest suite"
	@echo "test-js  - node unit tests for the chart-grid browser core"
	@echo "lint     - ruff correctness gate"
	@echo "types    - mypy on the annotated core engines"
	@echo "check    - lint + types + test"
	@echo "eval-nl  - run the NL->AST eval (needs DEEPSEEK_BACKTEST_API_KEY; costs model calls)"
	@echo "clean    - remove __pycache__ dirs"

install:
	$(PYTHON) -m pip install --upgrade pip
	$(PYTHON) -m pip install -r requirements.txt

dev:
	$(PYTHON) app.py

test:
	$(PYTHON) -m pytest tests -q --tb=short

test-js:
	node scripts/test_chart_grid_core.mjs

lint:
	$(PYTHON) -m ruff check app.py wsgi.py gunicorn.conf.py api core config data workers scripts services tests quantlab

types:
	$(PYTHON) -m mypy

check: lint types test

clean:
	$(PYTHON) -c "import pathlib,shutil; [shutil.rmtree(p) for p in pathlib.Path('.').rglob('__pycache__')]"

eval-nl:
	$(PYTHON) scripts/run_nl_eval.py
