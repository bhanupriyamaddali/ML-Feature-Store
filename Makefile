.PHONY: install test lint format up down clean

install:
	pip install -r requirements.txt
	pip install ruff mypy pytest-cov

test:
	cd src && pytest ../tests/unit/ -v --cov=. --cov-report=term-missing

lint:
	ruff check src/ tests/

format:
	ruff format src/ tests/

type-check:
	mypy src/ --ignore-missing-imports

up:
	docker-compose up -d

down:
	docker-compose down

clean:
	find . -type d -name __pycache__ -exec rm -rf {} +
	find . -name "*.pyc" -delete
	rm -rf .pytest_cache .mypy_cache .ruff_cache coverage.xml htmlcov/

demo:
	cd src && python -c "\
from store.online_store import OnlineStore; \
s = OnlineStore(); \
print('Online store connected:', s.health_check())"
