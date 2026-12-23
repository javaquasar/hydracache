/* §204 clock-only fixed work. The controller checks each receipt before releasing the next position. */
#define _GNU_SOURCE
#include <errno.h>
#include <inttypes.h>
#include <sched.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/resource.h>
#include <sys/syscall.h>
#include <time.h>
#include <unistd.h>

enum { assigned_cpu = 2, position_count = 24 };
static const uint64_t base_iterations = UINT64_C(10000000);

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

struct receipt {
    const char *stage;
    int error;
    pid_t pid, tid;
    char boot_id[37];
    uint64_t monotonic_resolution_ns, thread_resolution_ns;
    struct snapshot before, after;
    uint64_t outer_start_ns, outer_finish_ns, outer_cpu_start_ns, outer_cpu_finish_ns;
    uint64_t work_start_ns, work_finish_ns, work_cpu_start_ns, work_cpu_finish_ns;
    uint64_t result;
    bool worked;
};

static __attribute__((noinline, noclone)) uint64_t work204(uint64_t iterations)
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

static bool nondecreasing(const struct snapshot *before, const struct snapshot *after)
{
    return before->wall_ns <= after->wall_ns &&
           before->thread_cpu_ns <= after->thread_cpu_ns &&
           us(before->usage.ru_utime) <= us(after->usage.ru_utime) &&
           us(before->usage.ru_stime) <= us(after->usage.ru_stime) &&
           before->usage.ru_nvcsw <= after->usage.ru_nvcsw &&
           before->usage.ru_nivcsw <= after->usage.ru_nivcsw &&
           before->sched_run_ns <= after->sched_run_ns &&
           before->sched_wait_ns <= after->sched_wait_ns &&
           before->sched_slices <= after->sched_slices;
}

static void measure(const struct position *p, struct receipt *r,
                    const struct snapshot *previous_after)
{
#define REQUIRE(call, failure) do { if ((call) < 0) { r->stage = failure; goto done; } } while (0)
#define CHECK(condition, failure) do { if (!(condition)) { errno = EPROTO; r->stage = failure; goto done; } } while (0)

    r->stage = take_snapshot(&r->before, true);
    if (r->stage)
        goto done;
    CHECK(r->before.wall_ns > 0 && r->before.thread_cpu_ns > 0, "before_clocks");
    CHECK(previous_after == NULL || nondecreasing(previous_after, &r->before),
          "between_positions");

    REQUIRE(sample_clock(CLOCK_MONOTONIC, &r->outer_start_ns), "outer_start_clock");
    REQUIRE(sample_clock(CLOCK_THREAD_CPUTIME_ID, &r->outer_cpu_start_ns), "outer_start_cpu");
    REQUIRE(sample_clock(CLOCK_THREAD_CPUTIME_ID, &r->work_cpu_start_ns), "work_start_cpu");
    REQUIRE(sample_clock(CLOCK_MONOTONIC, &r->work_start_ns), "work_start_clock");
    r->result = work204(p->iterations);
    r->worked = true;
    REQUIRE(sample_clock(CLOCK_MONOTONIC, &r->work_finish_ns), "work_finish_clock");
    REQUIRE(sample_clock(CLOCK_THREAD_CPUTIME_ID, &r->work_cpu_finish_ns), "work_finish_cpu");
    REQUIRE(sample_clock(CLOCK_THREAD_CPUTIME_ID, &r->outer_cpu_finish_ns), "outer_finish_cpu");
    REQUIRE(sample_clock(CLOCK_MONOTONIC, &r->outer_finish_ns), "outer_finish_clock");
    r->stage = take_snapshot(&r->after, false);
    if (r->stage)
        goto done;

    CHECK(r->result == p->expected, "work_result");
    CHECK(nondecreasing(&r->before, &r->after), "snapshot_counters");
    CHECK(r->before.wall_ns <= r->outer_start_ns &&
          r->outer_start_ns <= r->work_start_ns && r->work_start_ns < r->work_finish_ns &&
          r->work_finish_ns <= r->outer_finish_ns && r->outer_finish_ns <= r->after.wall_ns &&
          r->before.thread_cpu_ns <= r->outer_cpu_start_ns &&
          r->outer_cpu_start_ns <= r->work_cpu_start_ns &&
          r->work_cpu_start_ns < r->work_cpu_finish_ns &&
          r->work_cpu_finish_ns <= r->outer_cpu_finish_ns &&
          r->outer_cpu_finish_ns <= r->after.thread_cpu_ns, "intervals");

done:
    r->error = r->stage ? errno : 0;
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

static int report(const struct position *p, const struct receipt *r)
{
    printf("{\"schema_version\":204,\"status\":\"%s\",\"stage\":", r->stage ? "error" : "ok");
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
    fputs(",\"group\":null}\n", stdout);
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
    if (arm == NULL || strlen(arm) != 1 || *arm != 'C' ||
        !parse_uint(strtok_r(NULL, space, &save), &expected) ||
        strtok_r(NULL, space, &save) != NULL || index > position_count ||
        index == 0 || repeat < 1 || repeat > 2)
        return false;
    *p = (struct position){(unsigned)index, (unsigned)repeat, iterations, *arm, expected};
    /* The second half mirrors the first half, including the center pair. */
    static const unsigned first_half[] = {0, 1, 2, 1, 2, 0, 2, 0, 1, 0, 2, 1};
    unsigned within = next <= position_count / 2 ? next - 1 : position_count - next;
    unsigned expected_repeat = next <= position_count / 2 ? 1 : 2;
    return index == next && repeat == expected_repeat &&
           iterations == first_half[within] * base_iterations;
}

int main(void)
{
    char line[160];
    pid_t pid = getpid();
    pid_t tid = (pid_t)syscall(SYS_gettid);
    char boot_id[37] = {0};
    struct snapshot previous_after = {0};

    for (unsigned next = 1; fgets(line, sizeof(line), stdin) != NULL; ++next) {
        struct position p = {0};
        struct receipt r = {
            .pid = getpid(), .tid = (pid_t)syscall(SYS_gettid),
            .before.cpu = -1, .after.cpu = -1,
        };
        if (next > position_count || !parse_position(line, &p, next)) {
            r.stage = "position_input";
            r.error = EPROTO;
        } else if (read_boot_id(r.boot_id) < 0) {
            r.stage = "boot_id";
            r.error = errno;
        } else if (r.pid != pid || r.tid != tid || tid != pid || tid <= 0 ||
                   (next > 1 && strcmp(r.boot_id, boot_id) != 0)) {
            r.stage = "identity";
            r.error = EPROTO;
        } else if (sample_resolution(CLOCK_MONOTONIC, &r.monotonic_resolution_ns) < 0 ||
                   sample_resolution(CLOCK_THREAD_CPUTIME_ID, &r.thread_resolution_ns) < 0) {
            r.stage = "clock_resolution";
            r.error = errno;
        } else if (!r.monotonic_resolution_ns || !r.thread_resolution_ns) {
            r.stage = "clock_resolution";
            r.error = EPROTO;
        } else {
            cpu_set_t mask;
            CPU_ZERO(&mask);
            CPU_SET(assigned_cpu, &mask);
            if (next == 1 && sched_setaffinity(0, sizeof(mask), &mask) < 0) {
                r.stage = "set_affinity";
                r.error = errno;
            } else {
                if (next == 1)
                    memcpy(boot_id, r.boot_id, sizeof(boot_id));
                measure(&p, &r, next == 1 ? NULL : &previous_after);
            }
        }
        if (report(&p, &r) < 0 || r.stage != NULL)
            return EXIT_FAILURE;
        previous_after = r.after;
    }
    return ferror(stdin) ? EXIT_FAILURE : EXIT_SUCCESS;
}
