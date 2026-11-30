# Third-party notices

## dsh-sync

This repository's snapshot / manifest model, its content-defined chunking
parameters and its session-log handling descend from
[HouxRay/DSH-remote-sync](https://github.com/HouxRay/DSH-remote-sync), used under
the MIT licence:

    MIT License

    Copyright (c) 2026 HouxRay

    Permission is hereby granted, free of charge, to any person obtaining a copy
    of this software and associated documentation files (the "Software"), to deal
    in the Software without restriction, including without limitation the rights
    to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
    copies of the Software, and to permit persons to whom the Software is
    furnished to do so, subject to the following conditions:

    The above copyright notice and this permission notice shall be included in all
    copies or substantial portions of the Software.

    THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
    IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
    FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
    AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
    LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
    OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
    SOFTWARE.

### What was reused, and what was not

Reused (ported to Python where relevant, or kept in the client):

- the content-addressed object store with two-level fan-out (`objects/ab/cdef...`);
- immutable snapshots named by a monotonically increasing revision, and `HEAD`
  as the single commit point;
- three-way reconciliation with the rules "a local-only file is never deleted"
  and "archive before overwriting";
- Gear-hash content-defined chunking (min 16 KiB, average 64 KiB, max 256 KiB);
- the DSH session-log conventions: zstd frame layout and the `projectKey()`
  directory encoding.

Written fresh for this project:

- the HTTP protocol, the lease model, the token model and the Python server;
- the fixes for the two session-restore defects described in the repository's
  history (frame lengths read from the format rather than the decoder; session
  directory names produced by the host's escaping rules).

### DSH itself

The client component talks to DeepSeek Harness's on-disk session format. DSH is
a separate product; its licence is not reproduced here and this project ships
none of its code.
