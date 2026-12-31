# Allowed operational command prefixes for execute_junos_command and
# execute_junos_command_batch in --read-only mode.
#
# - Each line is a prefix of space-separated tokens. Literal tokens must be
#   full Junos keywords (abbreviations such as "sh" are rejected); tokens with
#   regex metacharacters are matched as a full regex against one word.
# - A final "$" token forbids further words: "show version $" allows
#   "show version" (and pipe stages), but not "show version detail".
# - Pipe stages are checked separately: only "| display ..." and
#   "| compare ..." are allowed, the stages the device applies over NETCONF.
#   Text filters (match, count, last, ...) are ignored by the device there and
#   are rejected, as are "| save", "| tee" and "| append".
# - A missing or empty file rejects every command.
show
# ping and traceroute send traffic from the router. Enable them only if your
# login class bounds them, e.g. with ping "count [0-9]{1,2}":
# ping
# traceroute
