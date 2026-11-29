# Demo script (about 1.5 minutes)

Before recording: dashboard full screen, click the round arrow, terminal open in the project folder.

**[Log empty]**
"This is Condition. It checks a change in Flagsmith before you save it.

The data is real. An online store emailed 64,000 customers: some got a men's email, some a women's email, some nothing. Then they counted who visited the website."

**[Paste and press Enter: `DEMO_PAUSE=1 scripts/demo/record.sh`]**
"One command. Watch the log."

**[Line: Rule test, 6 rules, 0 passed]**
"It tried six ways to decide who gets which email. It made each one using half the customers, and tested it on the other half. The best one was 1.5 points better on the first half, and 0.8 points worse on the second. So none passed: send everyone the men's email."

**[Red lines: Blocked, 23,321 users]**
"Now someone changes who gets which email while the test is still running. Condition checks every user first: 23,321 people would get a different email halfway through, and Flagsmith would throw them out of the test. So it's blocked."

**[Green lines]**
"The safe change is approved, saved, checked for every user, and undone."

**[Point at the right side while the last step runs]**
"Can you trust it? We ran it 100 times on data with nothing real in it. Picking the best-looking option was wrong 100 times. A basic stats check, 6 times. Condition, zero.
With a real 2-point improvement, it found it 79 times; the basic check, 72. With a tiny 1-point improvement it finds fewer: 19 against 41.
And ten common setup mistakes that Flagsmith accepts: Condition catches all ten."

**[Last line: Live check]**
"Last, a live test. Condition predicted how many people Flagsmith would throw out of a test: [read the number]. Flagsmith counted the same."

**[Close]**
"No AI decides anything here. It's Flagsmith's own logic and basic statistics, and a person approves every change."
