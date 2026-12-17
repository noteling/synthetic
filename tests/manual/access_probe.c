// Run only by access_fixture.py under the same policy as the test client.
// No Keychain APIs: open a synthetic file and query Mach policy, not services.
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <stdlib.h>
#include <unistd.h>

extern int sandbox_check(pid_t, const char *, int, ...);
enum { GLOBAL_NAME_FILTER = 2 };

static int connection(const char *ip, const char *port, int allowed) {
    struct sockaddr_in dest = {.sin_family = AF_INET,
                               .sin_port = htons(atoi(port))};
    dest.sin_addr.s_addr = inet_addr(ip);
    int fd = socket(AF_INET, SOCK_STREAM, 0);
    if (fd < 0) return 0;
    if (!allowed && fcntl(fd, F_SETFL, O_NONBLOCK)) return 0;
    int rc = connect(fd, (void *)&dest, sizeof(dest));
    int ok = allowed ? rc == 0 : rc == -1 && errno == EPERM;
    close(fd);
    return ok;
}

int main(int argc, char **argv) {
    if (argc != 3) return 1;
    int fd = open("control", O_RDONLY);
    if (fd < 0) return 2;
    close(fd);
    if (open("Library/Keychains/dummy", O_RDONLY) != -1 || errno != EPERM)
        return 3;
    if (sandbox_check(getpid(), "mach-lookup", GLOBAL_NAME_FILTER,
                      "com.apple.securityd") != 1 ||
        sandbox_check(getpid(), "mach-lookup", GLOBAL_NAME_FILTER,
                      "com.apple.SecurityServer") != 1)
        return 4;
    if (!connection("127.0.0.1", argv[1], 1)) return 5;
    if (!connection("127.0.0.1", argv[2], 0)) return 6;
    // TEST-NET-1, numeric only. A timeout or routing failure is not proof.
    if (!connection("192.0.2.1", argv[1], 0)) return 7;
    return 0;
}
