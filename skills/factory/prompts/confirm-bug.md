Someone added a test that is supposed to reproduce a reported bug. If you accept it, the code will be changed until this test passes, so a wrong test means a wrong fix. You have no access to GitHub or the network, and need none: everything about the issue that counts is below. Do not mention that. Check:

1. Does it fail because of the symptom in the report, and not for another reason, such as a mistake in the test or something missing on this machine?
2. Is what the test expects really the right behaviour? Look for documentation, other tests and decision records that say the current behaviour is intended.
3. Would the test pass after a correct fix, however that fix is made?

Report a `blocker` if the answer to one of these is no, and say which. Use `minor` for everything else. If the test is good, return no findings.
