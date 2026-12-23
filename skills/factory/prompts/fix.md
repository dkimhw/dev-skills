## This is a bug

A test that fails because of it is in the worktree already, and has been confirmed. Leave that test as it is: the script runs it as it was confirmed, and puts it back if you change it. Add other tests beside it, in the same file too, for the cases it does not cover.

Find the cause before you change anything: name three possible causes, say for each what you would see if it were true, and check that. Fix the cause, where it is, and not the symptom at the place where it shows. Look for other callers with the same problem. Remove any logging you added.

Put the cause in `summary`: what was wrong and since when it could go wrong, in one or two sentences.
