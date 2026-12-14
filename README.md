# manhunt

Find Linux system calls and C library functions by describing what you want to do.

```sh
manhunt get file size
```

That search brings up `stat(2)`. You can preview the header, function signature,
and return value, then press **Enter** to read the full man page.

It also works the other way around. If you see `open` fail with `ENOENT` in a
trace, run `manhunt open ENOENT` and press **Enter** to jump to that error.

## Try it

You need Python 3.8+ with `curses`, `man`, and the C development man pages
(`manpages-dev` on Debian and Ubuntu). No pip packages are required.

From the project directory, run `./manhunt get file size`. The first run builds
a local index. Later runs check for changes automatically.

To install it for your user account, copy the script to a directory on your PATH.

```sh
install -Dm755 manhunt.py "$HOME/.local/bin/manhunt"
```

## Search

```sh
manhunt get current working directory
manhunt st_mtime                 # Find a struct field
manhunt 2 read                   # Limit results to system calls
manhunt -l -n 3 allocate memory  # Print the top three results
```

Use `manhunt -s getpid` to see just the header and declaration.

```c
#include <unistd.h>

pid_t getpid(void);
```

## Browse

| Key | Action |
| --- | --- |
| `j` / `k` | Move down / up |
| `Enter` | Open the selected page |
| `/` | Filter results or find text in a page |
| `:` | Start another search |
| `s` / `R` / `E` / `e` | Jump to synopsis, return value, errors, or examples |
| `r` | Follow a SEE ALSO reference |
| `q` / `qq` | Go back / quit |
| `?` | Show all keys |

## What gets searched?

manhunt works offline with the manuals installed on your machine. It searches
system calls (section 2), library functions (section 3), and related type pages
(`2type` and `3type`). For shell commands like `ls` and `grep`, use `man` or
`apropos`.
