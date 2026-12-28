OS=$(shell uname -s)
ifneq ("$(wildcard .git)","")
CFLAGS?=-g -Wall
VERSION := $(shell git describe --dirty --tags | sed 's/^v//')
CURR_VERSION := $(shell sed 's/^\#define VERSION "\(.*\)"$$/\1/' version.h 2>/dev/null)
else
BASE_VERSION := $(shell cat base_version)
endif
ifeq ($(OS),Linux)
PREFIX?=/usr
MANDIR?=$(PREFIX)/share/man
LDLIBS?=-pthread -lutil
INSTGROUP?=root
else
PREFIX?=/usr/local
MANDIR?=$(PREFIX)/man
INSTGROUP?=wheel
ifneq ($(OS),Darwin)
LDLIBS?=-lpthread -lutil
endif
endif
DESTDIR?= ""
BINDIR?=$(PREFIX)/bin
SHAREDIR=$(PREFIX)/share/kplex
# Message catalogues: none by default (English only), LANGS=all, or a list
# such as LANGS="fr de"
LANGS?=
AVAILLANGS:=$(notdir $(wildcard msg/*))
ifeq ($(strip $(LANGS)),all)
CATLANGS:=$(AVAILLANGS)
else
CATLANGS:=$(strip $(LANGS))
endif
ifneq ($(filter-out $(AVAILLANGS),$(CATLANGS)),)
$(error No message catalogue for: $(filter-out $(AVAILLANGS),$(CATLANGS)). Available: $(AVAILLANGS))
endif
LOCALES=$(CATLANGS:%=%.cat)

objects=kplex.o fileio.o serial.o bcast.o tcp.o options.o error.o lookup.o mcast.o gofree.o udp.o events.o

all: version kplex $(LOCALES)

.PHONY: version
version:
	@if [ "$(VERSION)" != "$(CURR_VERSION)" ]; then \
	echo '#define VERSION "'$(VERSION)'"' > version.h; \
	fi

kplex: $(objects)
	$(CC) $(CFLAGS) -o kplex $(objects) $(LDLIBS)

tcp.o: tcp.h
gofree.o: tcp.h
$(objects): kplex.h
kplex.o: kplex.c kplex_mods.h version.h
	$(CC) $(CFLAGS) -c -DSHAREDIR=\"$(SHAREDIR)\" kplex.c

version.h:
	@echo '#define VERSION "'$(BASE_VERSION)'"' > version.h

# glibc's gencat decodes the UTF-8 catalogues using the locale
%.cat: msg/%
	LC_ALL=C.UTF-8 gencat $@ $<

$(LOCALES):

install: kplex $(LOCALES)
	test -d $(DESTDIR)$(BINDIR)  || install -d -g $(INSTGROUP) -o root -m 755 $(DESTDIR)$(BINDIR)
	install -g $(INSTGROUP) -o root -m 755 kplex $(DESTDIR)$(BINDIR)/kplex
	test -d $(DESTDIR)$(MANDIR)/man1 || install -d -g $(INSTGROUP) -o root -m 755 $(DESTDIR)$(MANDIR)/man1
	gzip -c kplex.1 > $(DESTDIR)$(MANDIR)/man1/kplex.1.gz
	$(if $(CATLANGS),for d in $(SHAREDIR) $(SHAREDIR)/locale $(CATLANGS:%=$(SHAREDIR)/locale/%); do \
	    test -d $(DESTDIR)$$d || install -d -g $(INSTGROUP) -o root -m 755 $(DESTDIR)$$d || exit 1; \
	done; \
	for l in $(CATLANGS); do \
	    install -g $(INSTGROUP) -o root -m 644 $$l.cat $(DESTDIR)$(SHAREDIR)/locale/$$l/kplex.cat || exit 1; \
	done)

uninstall:
	-rm -f $(DESTDIR)$(BINDIR)/kplex
	-rm -f $(DESTDIR)$(MANDIR)/man1/kplex.1.gz
	-rm -rf $(DESTDIR)$(SHAREDIR)

clean:
	-rm -f kplex $(objects)
	-rm -f $(AVAILLANGS:%=%.cat)

.PHONY: test
test: kplex
	python3 tests/test_kplex.py -v

.PHONY: release
release:
	sudo ./release
