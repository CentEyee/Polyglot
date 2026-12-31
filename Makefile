.PHONY: dev test sandbox api web example

dev:
	pip install -e ".[dev]"

test:
	pytest -q

sandbox:
	docker build --target sandbox -t polyglot-sandbox:latest .

api:
	uvicorn polyglot.api.main:app --reload --port 8000

web:
	cd frontend && npm install && npm run dev

example:
	@echo "Local demo repo: $(PWD)/examples/c-satadd"
	@echo "Instruction: Migrate this C library to safe idiomatic Rust"
