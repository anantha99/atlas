# Atlas Benchmark — flask

| Arm | Model | Pass | File F1 | Avg tokens | Tokens to 1st gold file | Avg wall (s) |
|---|---|---:|---:|---:|---:|---:|
| `cheap` | `deepseek/deepseek-v4.1-flash` | 0/2 | 0.00 | 132,581 | 6,823 | 31.2 |
| `cheap+atlas` | `deepseek/deepseek-v4.1-flash` | 0/2 | 0.00 | 129,450 | 9,966 | 82.5 |
| `frontier` | `anthropic/claude-sonnet-5.5` | 2/2 | 0.83 | 31,972 | 3,603 | 21.4 |
| `frontier+atlas` | `anthropic/claude-sonnet-5.5` | 2/2 | 0.83 | 35,384 | 6,352 | 22.2 |

## Per-task results

| Task | Arm | Tests | File F1 | Total tokens | 1st gold file tokens | Wall (s) |
|---|---|---|---:|---:|---:|---:|
| `flask-6093` | `cheap` | FAIL | 0.00 | 132,859 | 6,523 | 40.5 |
| `flask-6093` | `cheap+atlas` | FAIL | 0.00 | 127,036 | 9,850 | 62.5 |
| `flask-6093` | `frontier` | PASS | 0.67 | 42,303 | 3,274 | 21.0 |
| `flask-6093` | `frontier+atlas` | PASS | 0.67 | 45,690 | 5,894 | 26.0 |
| `flask-5786` | `cheap` | FAIL | 0.00 | 132,303 | 7,123 | 21.8 |
| `flask-5786` | `cheap+atlas` | FAIL | 0.00 | 131,863 | 10,081 | 102.5 |
| `flask-5786` | `frontier` | PASS | 1.00 | 21,641 | 3,932 | 21.9 |
| `flask-5786` | `frontier+atlas` | PASS | 1.00 | 25,078 | 6,811 | 18.4 |
