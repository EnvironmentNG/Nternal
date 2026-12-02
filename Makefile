.PHONY: run test build bundle clean icons lint help

help:
	@sed -n '1,18p' Makefile

run:
	./run.sh

test:
	python3 -m unittest discover -s tests -v

build:
	./build.sh

bundle:
	./build.sh --bundle

icons:
	python3 scripts/make_icon.py

lint:
	python3 -m compileall -q nternal tests scripts
	@echo "Python sources compile."

clean:
	rm -rf .venv build dist *.spec bin/nternal nternal.cmd
	find . -type d -name __pycache__ -exec rm -rf {} +
	find . -name '*.pyc' -delete
	@echo "Cleaned."
