/* §203 fixed work. The controller checks each receipt before releasing the next position. */
#define _GNU_SOURCE
#include <errno.h>
#include <inttypes.h>
#include <linux/perf_event.h>
#include <sched.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/resource.h>
#include <sys/syscall.h>
#include <time.h>
#include <unistd.h>

enum { assigned_cpu = 2, position_count = 24 };
static const uint64_t base_iterations = UINT64_C(10000000);
static const uint64_t read_format = PERF_FORMAT_GROUP | PERF_FORMAT_ID |
                                    PERF_FORMAT_TOTAL_TIME_ENABLED | PERF_FORMAT_TOTAL_TIME_RUNNING;

struct position {
    unsigned index;
    unsigned repeat;
    uint64_t iterations;
    char arm;
    uint64_t expected;
};

struct snapshot {
    uint64_t wall_ns, thread_cpu_ns;
    struct rusage usage;
    uint64_t sched_run_ns, sched_wait_ns, sched_slices;
    cpu_set_t mask;
    int cpu;
    bool have_usage, have_sched, have_mask;
};

struct group {
    int instructions_fd, cycles_fd;
    uint64_t instructions_id, cycles_id, instructions, cycles;
    uint64_t enable_ack_ns, disable_request_ns;
    /* ABI order: nr, time_enabled, time_running, then pairs of value and ID. */
    uint64_t raw[7];
    ssize_t read_bytes;
    bool read_attempted, mapped;
};

struct receipt {
    const char *stage;
    int error;
    pid_t pid, tid;
    char boot_id[37];
    uint64_t monotonic_resolution_ns, thread_resolution_ns;
    struct snapshot before, after;
    struct group group;
    uint64_t outer_start_ns, outer_finish_ns, outer_cpu_start_ns, outer_cpu_finish_ns;
    uint64_t work_start_ns, work_finish_ns, work_cpu_start_ns, work_cpu_finish_ns;
    uint64_t result;
    bool worked;
};

static __attribute__((noinline, noclone)) uint64_t work203(uint64_t iterations)
{
    uint64_t value = 1;
    for (uint64_t i = 0; i < iterations; ++i) {
        value = value * 3 + 1;
        /* Keep the dependence and exactly one recurrence per iteration. */
        __asm__ volatile ("" : "+r" (value));
    }
    return value;
}

static uint64_t ns(struct timespec ts)
{
    return (uint64_t)ts.tv_sec * UINT64_C(1000000000) + (uint64_t)ts.tv_nsec;
}

static uint64_t us(struct timeval tv)
{
    return (uint64_t)tv.tv_sec * UINT64_C(1000000) + (uint64_t)tv.tv_usec;
}

static int sample_clock(clockid_t clock, uint64_t *sample)
{
    struct timespec value;
    if (clock_gettime(clock, &value) < 0)
        return -1;
    *sample = ns(value);
    return 0;
}

static int sample_resolution(clockid_t clock, uint64_t *sample)
{
    struct timespec value;
    if (clock_getres(clock, &value) < 0)
        return -1;
    *sample = ns(value);
    return 0;
}

static int read_boot_id(char result[37])
{
    FILE *file = fopen("/proc/sys/kernel/random/boot_id", "r");
    if (file == NULL)
        return -1;
    char line[64];
    bool complete = fgets(line, sizeof(line), file) != NULL;
    int read_error = ferror(file) ? errno : 0;
    if (fclose(file) != 0 && read_error == 0)
        read_error = errno;
    if (read_error != 0) {
        errno = read_error;
        return -1;
    }
    if (!complete || strlen(line) != 37 || line[36] != '\n')
        goto bad;
    for (size_t i = 0; i < 36; ++i) {
        if (i == 8 || i == 13 || i == 18 || i == 23) {
            if (line[i] != '-')
                goto bad;
        } else if (strchr("0123456789abcdef", line[i]) == NULL) {
            goto bad;
        }
    }
    memcpy(result, line, 36);
    result[36] = '\0';
    return 0;

bad:
    errno = EPROTO;
    return -1;
}

static int read_schedstat(struct snapshot *s)
{
    FILE *file = fopen("/proc/thread-self/schedstat", "r");
    if (file == NULL)
        return -1;
    int fields = fscanf(file, "%" SCNu64 " %" SCNu64 " %" SCNu64,
                        &s->sched_run_ns, &s->sched_wait_ns, &s->sched_slices);
    int read_error = ferror(file) ? errno : 0;
    if (fclose(file) != 0 && read_error == 0)
        read_error = errno;
    if (fields != 3 || read_error != 0) {
        errno = read_error ? read_error : EPROTO;
        return -1;
    }
    s->have_sched = true;
    return 0;
}

static bool placed(const struct snapshot *s)
{
    return s->have_mask && CPU_COUNT(&s->mask) == 1 && CPU_ISSET(assigned_cpu, &s->mask)
           && s->cpu == assigned_cpu;
}

static int snapshot_clocks(struct snapshot *s)
{
    if (sample_clock(CLOCK_MONOTONIC, &s->wall_ns) < 0)
        return -1;
    return sample_clock(CLOCK_THREAD_CPUTIME_ID, &s->thread_cpu_ns);
}

static const char *take_snapshot(struct snapshot *s, bool before)
{
    if (before && snapshot_clocks(s) < 0)
        return "before_clocks";
    if (sched_getaffinity(0, sizeof(s->mask), &s->mask) < 0)
        return before ? "before_affinity" : "after_affinity";
    s->have_mask = true;
    s->cpu = sched_getcpu();
    if (s->cpu < 0)
        return before ? "before_cpu" : "after_cpu";
    if (getrusage(RUSAGE_THREAD, &s->usage) < 0)
        return before ? "before_rusage" : "after_rusage";
    s->have_usage = true;
    if (read_schedstat(s) < 0)
        return before ? "before_schedstat" : "after_schedstat";
    if (!before && snapshot_clocks(s) < 0)
        return "after_clocks";
    if (!placed(s)) {
        errno = EPROTO;
        return before ? "before_placement" : "after_placement";
    }
    return NULL;
}

static int open_event(uint64_t config, int leader)
{
    struct perf_event_attr attr = {
        .type = PERF_TYPE_HARDWARE,
        .size = sizeof(attr),
        .config = config,
        .read_format = read_format,
        .disabled = leader == -1,
        .exclude_user = 0,
        .exclude_kernel = 1,
        .exclude_hv = 1,
    };
    return (int)syscall(SYS_perf_event_open, &attr, 0, -1, leader, PERF_FLAG_FD_CLOEXEC);
}

static const char *open_group(struct group *g)
{
    g->instructions_fd = open_event(PERF_COUNT_HW_INSTRUCTIONS, -1);
    if (g->instructions_fd < 0)
        return "perf_open_instructions";
    g->cycles_fd = open_event(PERF_COUNT_HW_CPU_CYCLES, g->instructions_fd);
    if (g->cycles_fd < 0)
        return "perf_open_cycles";
    if (ioctl(g->instructions_fd, PERF_EVENT_IOC_ID, &g->instructions_id) < 0)
        return "perf_id_instructions";
    if (ioctl(g->cycles_fd, PERF_EVENT_IOC_ID, &g->cycles_id) < 0)
        return "perf_id_cycles";
    if (!g->instructions_id || !g->cycles_id || g->instructions_id == g->cycles_id) {
        errno = EPROTO;
        return "perf_duplicate_or_missing_id";
    }
    return NULL;
}

static const char *read_group(struct group *g)
{
    g->read_attempted = true;
    g->read_bytes = read(g->instructions_fd, g->raw, sizeof(g->raw));
    if (g->read_bytes < 0)
        return "perf_read";
    if (g->read_bytes != (ssize_t)sizeof(g->raw) || g->raw[0] != 2) {
        errno = EPROTO;
        return "perf_read_size";
    }
    for (size_t i = 3; i < 7; i += 2) {
        if (g->raw[i + 1] == g->instructions_id)
            g->instructions = g->raw[i];
        else if (g->raw[i + 1] == g->cycles_id)
            g->cycles = g->raw[i];
    }
    if (g->raw[4] == g->raw[6] ||
        !((g->raw[4] == g->instructions_id && g->raw[6] == g->cycles_id) ||
          (g->raw[6] == g->instructions_id && g->raw[4] == g->cycles_id))) {
        errno = EPROTO;
        return "perf_read_id";
    }
    g->mapped = true;
    return NULL;
}

static void preserve_close(int fd, const char *stage, struct receipt *r)
{
    if (fd >= 0 && close(fd) < 0 && r->stage == NULL) {
        r->stage = stage;
        r->error = errno;
    }
}

static void measure(const struct position *p, struct receipt *r)
{
    struct group *g = &r->group;
    bool monitored = p->arm == 'B';
#define REQUIRE(call, failure) do { if ((call) < 0) { r->stage = failure; goto done; } } while (0)
#define CHECK(condition, failure) do { if (!(condition)) { errno = EPROTO; r->stage = failure; goto done; } } while (0)

    r->stage = take_snapshot(&r->before, true);
    if (r->stage)
        goto done;
    if (monitored) {
        r->stage = open_group(g);
        if (r->stage)
            goto done;
    }

    REQUIRE(sample_clock(CLOCK_MONOTONIC, &r->outer_start_ns), "outer_start_clock");
    REQUIRE(sample_clock(CLOCK_THREAD_CPUTIME_ID, &r->outer_cpu_start_ns), "outer_start_cpu");
    if (monitored) {
        REQUIRE(ioctl(g->instructions_fd, PERF_EVENT_IOC_ENABLE, PERF_IOC_FLAG_GROUP), "perf_enable");
        REQUIRE(sample_clock(CLOCK_MONOTONIC, &g->enable_ack_ns), "perf_enable_ack");
    }
    REQUIRE(sample_clock(CLOCK_THREAD_CPUTIME_ID, &r->work_cpu_start_ns), "work_start_cpu");
    REQUIRE(sample_clock(CLOCK_MONOTONIC, &r->work_start_ns), "work_start_clock");
    r->result = work203(p->iterations);
    r->worked = true;
    REQUIRE(sample_clock(CLOCK_MONOTONIC, &r->work_finish_ns), "work_finish_clock");
    REQUIRE(sample_clock(CLOCK_THREAD_CPUTIME_ID, &r->work_cpu_finish_ns), "work_finish_cpu");
    if (monitored) {
        REQUIRE(sample_clock(CLOCK_MONOTONIC, &g->disable_request_ns), "perf_disable_request");
        REQUIRE(ioctl(g->instructions_fd, PERF_EVENT_IOC_DISABLE, PERF_IOC_FLAG_GROUP), "perf_disable");
        r->stage = read_group(g);
        if (r->stage)
            goto done;
    }
    REQUIRE(sample_clock(CLOCK_THREAD_CPUTIME_ID, &r->outer_cpu_finish_ns), "outer_finish_cpu");
    REQUIRE(sample_clock(CLOCK_MONOTONIC, &r->outer_finish_ns), "outer_finish_clock");
    r->stage = take_snapshot(&r->after, false);
    if (r->stage)
        goto done;

    CHECK(r->result == p->expected, "work_result");
    CHECK(r->before.wall_ns <= r->outer_start_ns &&
          r->outer_start_ns <= r->work_start_ns && r->work_start_ns < r->work_finish_ns &&
          r->work_finish_ns <= r->outer_finish_ns && r->outer_finish_ns <= r->after.wall_ns &&
          r->before.thread_cpu_ns <= r->outer_cpu_start_ns &&
          r->outer_cpu_start_ns <= r->work_cpu_start_ns &&
          r->work_cpu_start_ns < r->work_cpu_finish_ns &&
          r->work_cpu_finish_ns <= r->outer_cpu_finish_ns &&
          r->outer_cpu_finish_ns <= r->after.thread_cpu_ns, "intervals");
    if (monitored) {
        CHECK(r->outer_start_ns <= g->enable_ack_ns && g->enable_ack_ns <= r->work_start_ns &&
              r->work_finish_ns <= g->disable_request_ns &&
              g->disable_request_ns <= r->outer_finish_ns, "perf_intervals");
        CHECK(g->instructions && g->cycles && g->raw[1] && g->raw[2], "perf_zero_counter");
        CHECK(g->raw[1] == g->raw[2], "perf_multiplexing");
        CHECK((__uint128_t)100 * g->raw[1] >=
              (__uint128_t)98 * (r->work_cpu_finish_ns - r->work_cpu_start_ns), "perf_coverage");
    }

done:
    r->error = r->stage ? errno : 0;
    preserve_close(g->cycles_fd, "perf_close_cycles", r);
    preserve_close(g->instructions_fd, "perf_close_instructions", r);
#undef REQUIRE
#undef CHECK
}

static void field(const char *name, bool present, uint64_t value)
{
    printf(",\"%s\":", name);
    if (present)
        printf("%" PRIu64, value);
    else
        fputs("null", stdout);
}

static void stamp(const char *name, uint64_t value)
{
    field(name, value != 0, value);
}

static void duration(const char *name, uint64_t start, uint64_t finish)
{
    field(name, start && finish >= start, finish - start);
}

static void report_snapshot(const char *name, const struct snapshot *s)
{
    printf(",\"%s\":{\"cpu_mask\":", name);
    if (!s->have_mask) {
        fputs("null", stdout);
    } else {
        const char *delimiter = "";
        putchar('[');
        for (int i = 0; i < CPU_SETSIZE; ++i) {
            if (CPU_ISSET(i, &s->mask)) {
                printf("%s%d", delimiter, i);
                delimiter = ",";
            }
        }
        putchar(']');
    }
    field("cpu", s->cpu >= 0, (uint64_t)s->cpu);
    stamp("wall_ns", s->wall_ns);
    stamp("thread_cpu_ns", s->thread_cpu_ns);
    field("user_us", s->have_usage, us(s->usage.ru_utime));
    field("system_us", s->have_usage, us(s->usage.ru_stime));
    field("voluntary_csw", s->have_usage, (uint64_t)s->usage.ru_nvcsw);
    field("involuntary_csw", s->have_usage, (uint64_t)s->usage.ru_nivcsw);
    field("sched_run_ns", s->have_sched, s->sched_run_ns);
    field("sched_wait_ns", s->have_sched, s->sched_wait_ns);
    field("sched_slices", s->have_sched, s->sched_slices);
    putchar('}');
}

static void report_group(bool monitored, const struct group *g)
{
    if (!monitored) {
        fputs(",\"group\":null", stdout);
        return;
    }
    printf(",\"group\":{\"scope\":\"user\",\"pid\":0,\"cpu\":-1,\"exclude_user\":false"
           ",\"exclude_kernel\":true,\"exclude_hv\":true,\"type\":%d,\"instructions_config\":%d"
           ",\"cycles_config\":%d,\"read_format\":%" PRIu64,
           PERF_TYPE_HARDWARE, PERF_COUNT_HW_INSTRUCTIONS, PERF_COUNT_HW_CPU_CYCLES, read_format);
    field("instructions_fd", g->instructions_fd >= 0, (uint64_t)g->instructions_fd);
    field("cycles_fd", g->cycles_fd >= 0, (uint64_t)g->cycles_fd);
    stamp("instructions_id", g->instructions_id);
    stamp("cycles_id", g->cycles_id);
    field("instructions", g->mapped, g->instructions);
    field("cycles", g->mapped, g->cycles);
    field("enabled_ns", g->read_bytes >= 16, g->raw[1]);
    field("running_ns", g->read_bytes >= 24, g->raw[2]);
    stamp("enable_ack_ns", g->enable_ack_ns);
    stamp("disable_request_ns", g->disable_request_ns);
    field("read_nr", g->read_bytes >= 8, g->raw[0]);
    if (g->read_attempted)
        printf(",\"read_bytes\":%zd", g->read_bytes);
    else
        fputs(",\"read_bytes\":null", stdout);
    if (g->read_bytes == (ssize_t)sizeof(g->raw))
        printf(",\"read_ids\":[%" PRIu64 ",%" PRIu64 "],\"read_values\":[%" PRIu64 ",%" PRIu64 "]",
               g->raw[4], g->raw[6], g->raw[3], g->raw[5]);
    else
        fputs(",\"read_ids\":null,\"read_values\":null", stdout);
    fputs(",\"read_words\":[", stdout);
    for (ssize_t i = 0; i < g->read_bytes / (ssize_t)sizeof(uint64_t); ++i)
        printf("%s%" PRIu64, i ? "," : "", g->raw[i]);
    fputs("]}", stdout);
}

static int report(const struct position *p, const struct receipt *r)
{
    printf("{\"schema_version\":1,\"status\":\"%s\",\"stage\":", r->stage ? "error" : "ok");
    if (r->stage)
        printf("\"%s\"", r->stage);
    else
        fputs("null", stdout);
    printf(",\"errno\":%d,\"index\":%u,\"repeat\":%u,\"iterations\":%" PRIu64 ",\"arm\":",
           r->error, p->index, p->repeat, p->iterations);
    if (p->arm)
        printf("\"%c\"", p->arm);
    else
        fputs("null", stdout);
    field("expected", p->arm != '\0', p->expected);
    field("result", r->worked, r->result);
    printf(",\"pid\":%ld,\"tid\":%ld,\"boot_id\":", (long)r->pid, (long)r->tid);
    if (*r->boot_id)
        printf("\"%s\"", r->boot_id);
    else
        fputs("null", stdout);
    if (placed(&r->before) && placed(&r->after))
        printf(",\"cpu_mask\":[%d]", assigned_cpu);
    else
        fputs(",\"cpu_mask\":null", stdout);
    stamp("monotonic_resolution_ns", r->monotonic_resolution_ns);
    stamp("thread_resolution_ns", r->thread_resolution_ns);
    stamp("outer_start_ns", r->outer_start_ns);
    stamp("outer_finish_ns", r->outer_finish_ns);
    stamp("outer_cpu_start_ns", r->outer_cpu_start_ns);
    stamp("outer_cpu_finish_ns", r->outer_cpu_finish_ns);
    duration("cpu_ns", r->outer_cpu_start_ns, r->outer_cpu_finish_ns);
    duration("wall_ns", r->outer_start_ns, r->outer_finish_ns);
    stamp("work_start_ns", r->work_start_ns);
    stamp("work_finish_ns", r->work_finish_ns);
    stamp("work_cpu_start_ns", r->work_cpu_start_ns);
    stamp("work_cpu_finish_ns", r->work_cpu_finish_ns);
    duration("work_cpu_ns", r->work_cpu_start_ns, r->work_cpu_finish_ns);
    report_snapshot("before", &r->before);
    report_snapshot("after", &r->after);
    report_group(p->arm == 'B', &r->group);
    fputs("}\n", stdout);
    return fflush(stdout) == 0 && !ferror(stdout) ? 0 : -1;
}

static bool parse_uint(const char *word, uint64_t *value)
{
    if (word == NULL || *word == '\0' ||
        strspn(word, "0123456789") != strlen(word))
        return false;
    errno = 0;
    uintmax_t parsed = strtoumax(word, NULL, 10);
    if (errno != 0 || parsed > UINT64_MAX)
        return false;
    *value = parsed;
    return true;
}

static bool parse_position(char *line, struct position *p, unsigned next)
{
    if (strchr(line, '\n') == NULL)
        return false;
    char *save;
    const char *space = " \t\r\n";
    uint64_t index, repeat, iterations, expected;
    if (!parse_uint(strtok_r(line, space, &save), &index) ||
        !parse_uint(strtok_r(NULL, space, &save), &repeat) ||
        !parse_uint(strtok_r(NULL, space, &save), &iterations))
        return false;
    const char *arm = strtok_r(NULL, space, &save);
    if (arm == NULL || strlen(arm) != 1 || (*arm != 'A' && *arm != 'B') ||
        !parse_uint(strtok_r(NULL, space, &save), &expected) ||
        strtok_r(NULL, space, &save) != NULL || index > position_count ||
        index == 0 || repeat < 1 || repeat > 2)
        return false;
    *p = (struct position){(unsigned)index, (unsigned)repeat, iterations, *arm, expected};
    unsigned within = (next - 1) % 12;
    unsigned size = within / 4;
    unsigned expected_repeat = next <= 12 ? 1 : 2;
    const char *arms = expected_repeat == 1 ? "ABBA" : "BAAB";
    if (expected_repeat == 2)
        size = 2 - size;
    return index == next && repeat == expected_repeat &&
           iterations == size * base_iterations && *arm == arms[within % 4];
}

int main(void)
{
    char line[160];
    for (unsigned next = 1; fgets(line, sizeof(line), stdin) != NULL; ++next) {
        struct position p = {0};
        struct receipt r = {
            .pid = getpid(), .tid = (pid_t)syscall(SYS_gettid),
            .before.cpu = -1, .after.cpu = -1,
            .group.instructions_fd = -1, .group.cycles_fd = -1,
        };
        if (next > position_count || !parse_position(line, &p, next)) {
            r.stage = "position_input";
            r.error = EPROTO;
        } else if (read_boot_id(r.boot_id) < 0) {
            r.stage = "boot_id";
            r.error = errno;
        } else if (sample_resolution(CLOCK_MONOTONIC, &r.monotonic_resolution_ns) < 0 ||
                   sample_resolution(CLOCK_THREAD_CPUTIME_ID, &r.thread_resolution_ns) < 0) {
            r.stage = "clock_resolution";
            r.error = errno;
        } else {
            cpu_set_t mask;
            CPU_ZERO(&mask);
            CPU_SET(assigned_cpu, &mask);
            if (next == 1 && sched_setaffinity(0, sizeof(mask), &mask) < 0) {
                r.stage = "set_affinity";
                r.error = errno;
            } else {
                measure(&p, &r);
            }
        }
        if (report(&p, &r) < 0 || r.stage != NULL)
            return EXIT_FAILURE;
    }
    return ferror(stdin) ? EXIT_FAILURE : EXIT_SUCCESS;
}
