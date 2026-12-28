# SPDX-License-Identifier: BSD-3-Clause
CARGO    ?= cargo
INSTALL  ?= install
PREFIX   ?= /usr
BINDIR   ?= $(PREFIX)/bin
DESTDIR  ?=

BIN      := target/release/sof-probes
HAVE_CARGO := $(shell command -v $(CARGO) 2>/dev/null)

.PHONY: all check test install uninstall clean

all:
ifneq ($(HAVE_CARGO),)
	$(CARGO) build --release --locked
else
	@echo "==> [NOTE] $(CARGO) not found; skipping sof-probes build"
endif

check:
ifneq ($(HAVE_CARGO),)
	$(CARGO) test --locked
else
	@echo "==> [NOTE] $(CARGO) not found; skipping sof-probes tests"
endif

test: check

install:
	@if [ -f "$(BIN)" ]; then \
		$(INSTALL) -d "$(DESTDIR)$(BINDIR)"; \
		$(INSTALL) -m 0755 "$(BIN)" "$(DESTDIR)$(BINDIR)/sof-probes"; \
	fi

uninstall:
	rm -f "$(DESTDIR)$(BINDIR)/sof-probes"

clean:
	rm -rf target
