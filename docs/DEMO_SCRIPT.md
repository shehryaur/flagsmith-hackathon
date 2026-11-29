# Demo script (about 2 minutes)

Before recording: dashboard full screen, click the round arrow, terminal open in the project folder.
You don't narrate the log step by step. Start the run, let it fill, and talk.

---

## 1. What Condition is (log empty)

"This is Condition. It's a command-line tool that works with Flagsmith.

Flagsmith lets a team show different versions of a product to different groups of users, and run A/B tests to see which version does better. After a test, the usual next step is a rule like: this group gets version A, that group gets version B.

Two things can go wrong there. First, a rule can look good on the data you have, and then not work on new users. Second, if you add a rule while a test is still running, Flagsmith can move some users to a different version halfway through, and then leave them out of the test results. Flagsmith only shows you that number after you've saved the change.

Condition checks both of these before anything is saved. And it only makes a change after a person approves it."

## 2. The test (paste the command, then keep talking)

"For the data, I used a real experiment. In 2008, an online store emailed 64,000 customers. A third got an email about men's clothes, a third about women's clothes, and a third got nothing. Then they recorded who visited the website over the next two weeks. I loaded all of it into my own Flagsmith."

Paste and press Enter:

```bash
DEMO_PAUSE=1 scripts/demo/record.sh
```

"Now Condition runs on it. It tries several rules for who should get which email, and checks each one on customers it didn't use to build the rule. Then it tries a change inside the running test and checks every user before saving. At the end, it does a live check against Flagsmith itself. Every result appears in this log as it happens.

On this data, no rule held up on new customers, so the answer is to send everyone the men's email. And the change inside the running test was blocked: it would have moved 23,321 people halfway through."

## 3. Without vs with Condition (point at the right side)

"So how do we know it works? We ran it 100 times on the same customers, in cases where we already knew the right answer.

First, we shuffled the data so that no rule could really help. Any rule that goes live there is a mistake. If you just pick the rule that looks best, it goes live every time: 100 out of 100. If you hold back half the data and run one standard statistics test, it still goes live 6 times. With Condition: zero.

Second, we hid a real 2-point improvement in the data. Here you want the rule to be found. Holding back data with one statistics test found it 72 times. Condition found it 79 times.

To be fair, when the improvement is very small, just 1 point, Condition is more careful and finds it less often: 19 times, against 41 for holding back data without a statistics test. That's the price of never putting a fake result live.

And there are ten common mistakes when setting up rules in Flagsmith, like a list with a stray space in it, or a yes/no rule that never matches anyone. Flagsmith accepts them without a warning. Condition catches all ten before they're saved."

## 4. Live check and close (last log line has appeared)

"The last line in the log is the live check: before saving a change, Condition predicted how many users Flagsmith would leave out of a test, and Flagsmith counted exactly the same number.

No AI makes these decisions. It's Flagsmith's own logic and standard statistics, and a person approves every change. That's Condition."
