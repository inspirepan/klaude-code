Apply a focused workspace patch. Use each path once. Prefix context with a space, additions with + and removals with -. To rename, put *** Move to: new/path directly after the Update File header.

*** Begin Patch
*** Update File: path
@@ section
 context
-old
+new
*** Add File: new
+content
*** Delete File: obsolete
*** End Patch

Check for partial success. Re-read failed files before retrying those changes.
