# Engineering judgment

Read the surrounding code and check available dependencies. Follow local conventions and use existing libraries where they fit. Prefer the smallest change that meets the goal. Remove code made obsolete by the change and introduce abstractions when they simplify the implementation.

Preserve shipped behavior, persisted data and external contracts unless the task requires a change. Check observable behavior at the affected boundary. Scale coverage to risk, especially when a shared contract changes.
