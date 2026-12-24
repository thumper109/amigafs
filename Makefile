# SPDX-License-Identifier: GPL-3.0-or-later

CC            := m68k-amigaos-gcc
BUILD_DATE    := $(shell date '+%Y-%m-%d')
AMIGA_DATE    := $(shell date '+%-d.%-m.%Y')
VERSION       ?= $(BUILD_DATE)
AMIGA_VER_NUM := $(shell echo "$(VERSION)" | sed -n 's/^v\{0,1\}\([0-9][0-9]*\.[0-9][0-9]*\).*/\1/p')
ifeq ($(strip $(AMIGA_VER_NUM)),)
AMIGA_VER_NUM := 0.0
endif
CFLAGS        := -O2 -noixemul -m68000 -Wall -Wextra -Wno-unused-parameter \
                 -DAMIGAFS_VERSION=\"$(VERSION)\" \
                 -DAMIGAFS_AMIGA_VER=\"$(AMIGA_VER_NUM)\" \
                 -DAMIGAFS_AMIGA_DATE=\"$(AMIGA_DATE)\" \
                 -Iprotocol -Iamiga
TARGET  := amiga/amigafsd
SRCS    := amiga/main.c \
           amiga/proto_io.c \
           amiga/dos_ops.c \
           amiga/disk_ops.c \
           amiga/open_files.c \
           amiga/handler.c
OBJS    := $(SRCS:.c=.o)

.PHONY: all clean test macos-app linux-app linux-appimage amiga-pkg

all: $(TARGET)

$(TARGET): $(OBJS)
	$(CC) $(CFLAGS) $(OBJS) -o $@

amiga/%.o: amiga/%.c protocol/amigafs_proto.h
	$(CC) $(CFLAGS) -c $< -o $@

amiga-pkg: $(TARGET)
	amiga/package_amiga.sh --version "$(VERSION)"

macos-app:
	macos/build_app.sh --version "$(VERSION)"

linux-app:
	linux/install_desktop.sh

linux-appimage:
	linux/build_appimage.sh --version "$(VERSION)"

test:
	python3 -m unittest discover -s tests -v

clean:
	rm -f $(TARGET) $(OBJS)
	rm -rf macos/AmigaFS.app dist build
