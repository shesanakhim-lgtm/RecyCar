# Measures database and model response times

import re
import statistics
import sys
import time

import bot

SEARCHES = [
    ("vehicle + part", ("BMW", ["X5"], 2016, "window regulator, window motor", "left", None, None)),
    ("family of models", ("Mercedes-Benz", ["E350", "E550", "E-Class"], 2012, "alternator, generator", None, None, None)),
    ("part number only", (None, None, None, None, None, None, "73310SY8A00")),
]
SEARCH_SQL = "select count(*) from find_parts(%s, %s, %s, %s, %s, %s, %s, 8)"


# Median time in milliseconds over a few runs
def timed(function, repeat=5):
    times = []
    for _ in range(repeat):
        started = time.perf_counter()
        function()
        times.append((time.perf_counter() - started) * 1000)
    return statistics.median(times)


def main():
    print("DATABASE")
    started = time.perf_counter()
    try:
        bot.query("select 1")
    except Exception as exc:
        sys.exit(f"Cannot connect: {str(exc).strip()[:300]}")
    connect_ms = (time.perf_counter() - started) * 1000
    print(f"  1. open connection (once at start)      {connect_ms:8.0f} ms")

    ping_ms = timed(lambda: bot.query("select 1"))
    print(f"  2. trip to the database and back        {ping_ms:8.0f} ms   <- pure network")

    worst_inside = 0.0
    for label, params in SEARCHES:
        total_ms = timed(lambda: bot.query(SEARCH_SQL, params))
        plan = bot.query("explain (analyze, timing off) " + SEARCH_SQL, params)
        inside = None
        for row in plan:
            found = re.search(r"Execution Time: ([\d.]+) ms", str(row[0]))
            if found:
                inside = float(found.group(1))
        worst_inside = max(worst_inside, inside or 0.0)
        inside_text = f"{inside:6.1f} ms inside the database" if inside is not None else "n/a"
        print(f"  3. search, {label:<18}          {total_ms:8.0f} ms   of which {inside_text}")

    print()
    if ping_ms > 150:
        print(f"  -> Each search costs about {ping_ms:.0f} ms just travelling to the database and back.")
        print("     The database is far away from this computer. A Supabase project in a region")
        print("     close to where the bot runs brings this down to a few milliseconds.")
    else:
        print("  -> Network distance to the database is fine.")
    if worst_inside > 50:
        print(f"  -> The search itself takes up to {worst_inside:.0f} ms inside the database. That is slower")
        print("     than it should be: run  python update_database.py  with the newest schema.sql.")
    else:
        print(f"  -> The search itself is fast (at most {worst_inside:.1f} ms inside the database).")

    if "--no-ai" in sys.argv:
        return

    print(f"\nAI MODEL: {bot.PROVIDER}  (one tiny question each; a real answer needs 2 of these plus the search)")
    if not bot.api_key_present():
        sys.exit(f"  {bot.API_KEY_NAME} is missing in the .env file.")
    print(f"  (waiting at most {bot.MODEL_TIMEOUT:.0f} seconds per model)")
    client = bot.make_client()
    for model in [bot.MODEL] + bot.FALLBACK_MODELS:
        print(f"  {model:<26} ", end="", flush=True)
        started = time.perf_counter()
        try:
            bot.call_with_timeout(lambda: bot.ask_once(client, model, "Reply with the single word OK."),
                                  bot.MODEL_TIMEOUT)
            print(f"{(time.perf_counter() - started) * 1000:8.0f} ms")
        except Exception as exc:
            print(f"FAILED after {(time.perf_counter() - started):.1f} s: {str(exc)[:110]}")
    print("\n  -> Compare these with the database numbers above: the larger one is your bottleneck.")


if __name__ == "__main__":
    main()
