# Demo video script (about 2 minutes)

## Before you record (not on camera)

```bash
cd ~/Desktop/flagsmith-hackathon
curl -s localhost:8000/health/          # Flagsmith running? If not: scripts/infra/up.sh
uv run condition dashboard --open       # opens http://127.0.0.1:8765
```

- Dashboard big on screen; a small terminal in a corner, already in the project folder.
- Do one practice run: `DEMO_PAUSE=1 scripts/demo/record.sh` (about 1:40).

## Recording

| Time | What you do | What you say |
|---|---|---|
| 0:00 | Dashboard on screen, nothing typed yet | "Teams use Flagsmith to give different customers different versions of their product. Before a change goes live, nobody checks two things: does it really help, and will it break an experiment that's already running? I built **Condition**, a command-line tool on top of Flagsmith that checks both." |
| 0:15 | Type `DEMO_PAUSE=1 scripts/demo/record.sh` and press Enter. The dashboard empties. | "One command runs the whole process. This dashboard shows what it's doing, live." |
| 0:20 | "Test" is running | "The data is real: an online clothing shop sent 64,000 customers either a men's email, a women's email, or nothing, and recorded who visited the website. I loaded them into my own self-hosted Flagsmith." |
| 0:35 | "Rules tested: 6 tested, 0 passed" and "+1.5 → −0.8 pts" appear | "It tried six rules for who should get which email. It builds each rule on half of the customers and checks it on the other half. The best rule looked 1.5 points better, but on customers it hadn't seen, it was 0.8 points worse. So none passed: send everyone the men's email." |
| 0:55 | "Unsafe change blocked: 23,321 people protected" | "Now someone tries a rule inside the experiment that's running. Flagsmith would accept it with no warning. Condition runs Flagsmith's own engine on all 64,000 customers first: 23,321 people would switch groups halfway through and spoil the experiment. Blocked." |
| 1:10 | "Approved", then "64,000 / 64,000 correct", then "Undone cleanly" | "The safe plan needs a person to approve it. Then it's applied through Flagsmith's official command-line tool, checked for every customer, and it can be undone exactly." |
| 1:25 | Terminal shows "11. Live proof"; wait for the box | "The last step is a live test. Before saving a change, Condition predicts how many people Flagsmith will drop from a running experiment. Then Flagsmith counts them itself." |
| 1:40 | "Prediction vs Flagsmith: N = N" appears | "Same number, exactly." |
| 1:45 | Scroll down to the dots | "We also ran it 100 times on data with nothing real to find. Picking the best-looking rule went live with a false result 100 times. A basic stats check, 6. Condition, zero, and it still finds real effects." |
| 1:58 | Back to top | "No AI makes these decisions: it's Flagsmith's own engine and standard statistics, and a person always approves. That's Condition." |

## If something goes wrong

- Dashboard says "Flagsmith off": run `scripts/infra/up.sh`, wait for it to finish, then retry.
- The prediction box doesn't appear: just re-run `scripts/demo/record.sh` (each run is independent).
- Need more time to talk: `DEMO_PAUSE=3 scripts/demo/record.sh` (about 2:20 of running).

## Don't say

- That it works for every product (it was tested on one dataset).
- That the AI skill was tested end to end (it wasn't).
- That it catches unknown problems (the breaking changes it checks are known ones).
