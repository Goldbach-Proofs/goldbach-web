PLAN = dict(paper_analysis="Define the base field before places", paper_estimate="100-200 declarations",
            statement="def IsConstant (x : Nat) := x = 0", lean_lines=100, files=1, modules=5,
            compile_minutes=12, replay_minutes=10)
REPORT = "\n\n## Declarations\nConstants.lean\n\n## Alignment\nMatches the field definition\n\n## Checks\nlake build passed"
