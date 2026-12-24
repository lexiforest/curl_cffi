.ONESHELL:
SHELL := bash

PYTHON ?= python3
PIP ?= $(PYTHON) -m pip

# this is the upstream libcurl-impersonate version
VERSION := 2.5.0
CURL_VERSION := curl-8_23_0

ifeq ($(OS),Windows_NT)
    CURRENT_USER := $(shell echo %USERNAME%)
else
    CURRENT_USER := $(shell whoami)
endif

$(CURL_VERSION):
	curl -fL --retry 3 https://github.com/curl/curl/archive/$(CURL_VERSION).tar.gz -o $(CURL_VERSION).tar.gz
	tar -xzf $(CURL_VERSION).tar.gz
	mv curl-$(CURL_VERSION) $(CURL_VERSION)

curl-impersonate-$(VERSION)/patches: $(CURL_VERSION)
	curl -fL --retry 3 "https://github.com/lexiforest/curl-impersonate/archive/refs/tags/v$(VERSION).tar.gz" \
		-o "curl-impersonate-$(VERSION).tar.gz"
	tar -xzf curl-impersonate-$(VERSION).tar.gz

.preprocessed: curl-impersonate-$(VERSION)/patches
	cd $(CURL_VERSION)
	# for p in $</curl*.patch; do patch -p1 < ../$$p; done
	patch -p1 < ../$</curl.patch
	# Re-generate the configure script
	autoreconf -fi
	mkdir -p ../include/curl
	cp -R include/curl/* ../include/curl/
	mkdir -p ../include/curl-impersonate
	cp ../curl-impersonate-$(VERSION)/include/curl-impersonate/decompress.h ../include/curl-impersonate/
	# Sentinel files: https://tech.davis-hansson.com/p/make/
	cd ..
	touch .preprocessed

local-curl: $(CURL_VERSION)
	cp /usr/local/lib/libcurl-impersonate* /Users/$(CURRENT_USER)/work/_temp/install/lib/
	cd $(CURL_VERSION)
	for p in ../curl-impersonate/patches/curl*.patch; do patch -p1 < ../$$p; done
	# Re-generate the configure script
	autoreconf -fi
	mkdir -p ../include/curl
	cp -R include/curl/* ../include/curl/
	# Sentinel files: https://tech.davis-hansson.com/p/make/
	touch .preprocessed

gen-const:
	$(PYTHON) scripts/generate_consts.py $(CURL_VERSION)

preprocess: .preprocessed
	@echo generating patched libcurl header files

install-editable:
	$(PIP) install -e .

build: .preprocessed
	rm -rf dist/
	$(PIP) install build
	$(PYTHON) -m build --wheel

lint:
	uv run ruff check --exclude issues

format:
	uv run ruff format --exclude issues

test:
	$(PYTHON) -bb -m pytest tests/unittest

clean:
	rm -rf build/ dist/ curl_cffi.egg-info/ $(CURL_VERSION)/ curl-impersonate-$(VERSION)/
	rm -rf curl_cffi/*.o curl_cffi/*.so curl_cffi/_wrapper.c
	rm -rf .preprocessed $(CURL_VERSION).tar.gz curl-impersonate-$(VERSION).tar.gz
	rm -rf include/

.PHONY: clean build test install-editable preprocess gen-const
