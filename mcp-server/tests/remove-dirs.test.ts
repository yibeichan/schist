// SPDX-FileCopyrightText: 2026 Yibei Chen
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import * as fs from "fs/promises";
import * as os from "os";
import * as path from "path";
import { removeDirs } from "./remove-dirs.js";

test("removeDirs removes the other directories when one removal fails, then reports it", async () => {
  const make = () => fs.mkdtemp(path.join(os.tmpdir(), "schist-remove-dirs-"));
  const first = await make();
  const last = await make();
  // A NUL byte is an invalid path on every platform and for every user.
  await expect(removeDirs([first, "invalid\0path", last])).rejects.toThrow(/null bytes/);
  await expect(fs.access(first)).rejects.toThrow();
  await expect(fs.access(last)).rejects.toThrow();
});
