PY ?= python3

.PHONY: help install test test-unit test-integration bench serve demo clean

help:
	@echo "install      install the SDK, engine, server and dev dependencies"
	@echo "test         run the full suite"
	@echo "test-unit    run unit tests only"
	@echo "test-store   run the SQLite + PostgreSQL conformance suite"
	@echo "bench        run the benchmark and regenerate docs/benchmark-results.md"
	@echo "serve        run the API + dashboard on :8000"
	@echo "demo         capture every scenario, then serve"

install:
	$(PY) -m pip install -e ".[all]"

test:
	$(PY) -m pytest tests -q

test-unit:
	$(PY) -m pytest tests/unit -q

test-integration:
	$(PY) -m pytest tests/integration -q

test-store:
	$(PY) -m pytest tests/integration/test_store_conformance.py -q

bench:
	$(PY) tests/benchmark/run_benchmark.py --seeds 10

serve:
	$(PY) -m reprocase_server

demo:
	@for s in none wrong_transaction tool_timeout malformed_response \
	          invalid_eligibility missing_tool incorrect_final_response duplicate_tool; do \
	  echo "--- $$s"; $(PY) -m refund_agent.cli --scenario $$s >/dev/null 2>&1 || true; \
	done
	@echo "traces written to ./agent_runs"

clean:
	rm -rf .pytest_cache **/__pycache__ agent_runs generated_tests reprocase.db
