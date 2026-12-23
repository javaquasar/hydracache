"""Post hoc §193 sensitivity. Keep delay, service time and duration fixed."""
import json

from d1_virtual import CELLS, COUNT, ONE, REPEATED, SECOND, WINDOWS, need, read_virtual, rows_on_clock


def compare(rate):
    step = (SECOND + rate - 1) // rate
    spaced = tuple((200+1000*i, 70_000) for i in range(5))
    result = {}
    for name, pauses in (("one", ONE), ("close", REPEATED), ("apart", spaced)):
        need(sum(n for _, n in pauses) == 350_000, "different total")
        rows = rows_on_clock(rate, COUNT, pauses, step*3//4, step*4//5)
        lag = [s-d for d, s, _, _ in rows]
        metrics = read_virtual(rows, rate, COUNT)
        recovery = {}
        for mult in WINDOWS:
            below = [x < mult*step for x in lag]
            ends = [i for i in range(1, COUNT) if below[i] and not below[i-1]]
            need(below[-1] and len(ends) == metrics["thresholds"][str(mult)]["episodes"]
                 == (5 if name == "apart" else 1), "unexpected number of episodes")
            recovery[str(mult)] = ends
        result[name] = dict(peak_ns=max(lag), count_with_debt=metrics["count_with_debt"],
                            below_threshold_ids=recovery)
    need(result["one"]["below_threshold_ids"] == result["close"]["below_threshold_ids"]
         and result["apart"]["peak_ns"] == 70_000, "unexpected recovery")
    return result


if __name__ == "__main__":
    print(json.dumps({cell: compare(rate) for cell,rate in CELLS.items() if rate}, indent=2))
