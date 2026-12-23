# SPDX-License-Identifier: GPL-3.0-or-later

CC         := m68k-amigaos-gcc
BUILD_DATE := $(shell date '+%Y-%m-%d')
AMIGA_DATE := $(shell date '+%-d.%-m.%Y')
CFLAGS     := -O2 -noixemul -m68000 -Wall -Wextra -Wno-unused-parameter \
              -DAMIGAFS_BUILD_DATE=\"$(BUILD_DATE)\" \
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

.PHONY: all clean test macos-app linux-app

all: $(TARGET)

$(TARGET): $(OBJS)
	$(CC) $(CFLAGS) $(OBJS) -o $@

amiga/%.o: amiga/%.c protocol/amigafs_proto.h
	$(CC) $(CFLAGS) -c $< -o $@

macos-app:
	macos/build_app.sh

linux-app:
	linux/install_desktop.sh

test:
	python3 -m unittest discover -s tests -v

clean:
	rm -f $(TARGET) $(OBJS)
	rm -rf macos/AmigaFS.app
python3 linux/amigafs_gui.py