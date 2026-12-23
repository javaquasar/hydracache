"""Narrower measurement of each clock sample, same admission rules.

This class is embedded only in the distinct technical recovery scope. The
original per-packet 10 μs rejection threshold lives in tcp_interval().
"""
def select_clock_sample(group):
    if len(group) != 5 or any(row[1] > row[2] for row in group):
        raise ValueError("clock sample group invalid")
    return min(range(len(group)),key=lambda i: group[i][2]-group[i][1])


class NarrowHeaderClock(HeaderClock):
    def observe(self):
        with (self.base / "tcp-clock-all.tsv").open("x", encoding="ascii") as out:
            out.write("group\tindex\tselected\trealtime_ns\tmono_lo_ns\tmono_hi_ns\n")
            group=0
            while not self.stop.wait(.01):
                samples=[clock156() for _ in range(5)]
                chosen=select_clock_sample(samples)
                self.clocks.append(samples[chosen])
                for i,(real,l,r) in enumerate(samples):
                    out.write(f"{group}\t{i}\t{int(i==chosen)}\t{real}\t{l}\t{r}\n")
                group+=1
