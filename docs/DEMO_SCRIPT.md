# Demo script (about 2 minutes 20 seconds, ~350 words)

Before recording: dashboard full screen, click the round arrow, terminal open in the project folder.
Start the run and let the log fill on its own; don't narrate each line.

## 1. What Condition is (log empty)

"This is Condition, a command-line tool that works with Flagsmith.

Flagsmith lets you show different versions of your product to different groups of users, and A/B test them. After a test, teams usually add a rule like: this group gets version A, that group gets version B.

Two things can go wrong. The rule can look good on your data but fail on new users. And if you add it while a test is still running, some users get moved to a different version halfway through and are dropped from the results. Flagsmith only shows that number after you save.

Condition checks both before anything is saved, and a person approves every change."

## 2. The test (paste the command after the first paragraph)

"The data is a real experiment: an online store emailed 64,000 customers. A third got a men's clothing email, a third a women's, and a third nothing, and they tracked who visited the website. I loaded it into my own Flagsmith."

```bash
DEMO_PAUSE=1 scripts/demo/record.sh
```

"Condition now tries different rules for who gets which email, tests each one on customers it didn't use to build it, checks a change inside the running test, and finishes with a live check against Flagsmith.

Here, no rule held up, so everyone gets the men's email. And the change inside the running test is blocked: it would have moved 23,321 people."

## 3. Without vs with Condition (point at the right side)

"How do we know it works? We ran it 100 times where we already knew the answer.

When there was nothing real to find, picking the best-looking rule put it live 100 times. A standard statistics test, 6 times. Condition, zero.

When we hid a real 2-point improvement, the standard test found it 72 times. Condition, 79.

For a tiny 1-point improvement, Condition is more careful: 19, against 41 for a plain holdout. That's the cost of never shipping a fake result.

And ten common rule mistakes, like a list with a stray space, Flagsmith accepts without a warning. Condition catches all ten."

## 4. Close (last log line has appeared)

"The last line is the live check: Condition predicted how many users Flagsmith would drop, and Flagsmith counted the same number.

No AI makes these decisions, just Flagsmith's own logic and standard statistics, with a person approving every change. That's Condition."
