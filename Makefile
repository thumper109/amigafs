# SPDX-License-Identifier: GPL-3.0-or-later

CC      := m68k-amigaos-gcc
CFLAGS  := -O2 -noixemul -m68000 -Wall -Wextra -Wno-unused-parameter -Iprotocol -Iamiga
TARGET  := amiga/amigafsd
SRCS    := amiga/main.c \
           amiga/proto_io.c \
           amiga/dos_ops.c \
           amiga/disk_ops.c \
           amiga/open_files.c \
           amiga/handler.c
OBJS    := $(SRCS:.c=.o)

.PHONY: all clean test

all: $(TARGET)

$(TARGET): $(OBJS)
	$(CC) $(CFLAGS) $(OBJS) -o $@

amiga/%.o: amiga/%.c protocol/amigafs_proto.h
	$(CC) $(CFLAGS) -c $< -o $@

test:
	python3 -m unittest discover -s tests -v

clean:
	rm -f $(TARGET) $(OBJS)
