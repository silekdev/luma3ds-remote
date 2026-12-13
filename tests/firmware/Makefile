.PHONY: test
test:
	@dir=$$(mktemp -d) && trap 'rm -rf "$$dir"' EXIT && \
		$(CC) $(CPPFLAGS) $(CFLAGS) -std=c11 -Wall -Wextra -Werror \
		-I../../sysmodules/rosalina/include remote_control_protocol_test.c \
		../../sysmodules/rosalina/source/remote_control_protocol.c \
		$(LDFLAGS) -o "$$dir/remote_control_protocol_test" && \
		"$$dir/remote_control_protocol_test"
