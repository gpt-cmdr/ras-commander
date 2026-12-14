# Third-Party Notices

RAS Commander (`ras-commander`) is released under the [MIT License](LICENSE),
Copyright (c) 2024 William M. Katzenmeyer, P.E., C.F.M., CLB Engineering
Corporation. This file records the open-source projects whose code, data
structures, or designs are adapted in, or credited by, RAS Commander, and
reproduces their license notices. It is a disclosure for users and reviewers,
not legal advice.

The license texts below were copied verbatim from the upstream repositories at
the commits listed for each project; they are not paraphrased. Where a license
requires that its notice accompany copies of the covered code, this file is
included in the source distribution and in the installed wheel (under the
`licenses` folder of the `.dist-info` directory), alongside `LICENSE` and
[`ras_commander/fim/THIRD_PARTY_NOTICES.md`](ras_commander/fim/THIRD_PARTY_NOTICES.md).

Separately distributed packages that RAS Commander installs or can install
(for example `taudem-fast`, GPL-3.0-only, run only as a separate subprocess,
and the `ras-commander-fast-*` native engines) are listed in
[Third-Party Licenses](https://rascommander.info/ras/development/third_party_licenses/).
They are not reproduced here.

## Summary

| # | Project | License (SPDX) | Where it is adapted or credited |
|---|---|---|---|
| 1 | RAS2FIM-2D Step 05 (Andy Carter, PE) | BSD-3-Clause | `ras_commander/fim/{_aoi,_engine,_prepare,_products}.py` |
| 2 | [`rashdf`](https://github.com/fema-ffrd/rashdf) (fema-ffrd) | MIT | `ras_commander/hdf/` |
| 3 | [`pyHMT2D`](https://github.com/psu-efd/pyHMT2D/) (Xiaofeng Liu) | MIT | HDF utilities in `ras_commander/hdf/` |
| 4 | [`pydsstools`](https://github.com/gyanz/pydsstools) (Gyan Basyal) | MIT | Design reference for `ras_commander/dss/` (`RasDss`) |
| 5 | [`rivia`](https://github.com/gyanz/rivia) (Gyan Basyal; WEST Consultants, Inc.) | Apache-2.0 | `RasProcess` `StoreAllMaps` approach; conceptual basis for `HdfResultsQuery` |
| 6 | [`dssrip2`](https://github.com/mkoohafkan/dssrip2) (Michael Koohafkan et al.) | MIT | `ras_commander/dss/_hec_monolith.py` |
| 7 | [`funkshuns`](https://pypi.org/project/funkshuns/) (Sean Micek) | No license file in the PyPI release; used with explicit author permission | `unByte` adapted as `RasUtils.decode_byte_strings` in `ras_commander/RasUtils.py` |

The README [Acknowledgments](README.md#acknowledgments) describe these
contributions in more detail.

---

## 1. RAS2FIM-2D Step 05

- **Project:** ras2fim-2D, [`andycarter-pe/ras2fim-2d`](https://github.com/andycarter-pe/ras2fim-2d)
- **Author:** Andy Carter, PE, Center for Water and the Environment, The University of Texas at Austin
- **License:** BSD-3-Clause (`LICENSE.md`, upstream commit `3146f6479ebd979257561777734a2c97f70a6239`)
- **Adapted in:** `ras_commander/fim/_aoi.py`, `_engine.py`, `_prepare.py`, `_products.py`. The adapted portions (sample preparation, grid derivation, area-of-interest selection, engine adapter, and floodplain polygon logic of Step 05, `generate_depth_wsel_rasters_mp_05.py`) are reorganized for the RAS Commander API; they are not a copy of the ras2fim-2D command-line program.

The same notice, with the engine-packaging note, is kept next to the code in
[`ras_commander/fim/THIRD_PARTY_NOTICES.md`](ras_commander/fim/THIRD_PARTY_NOTICES.md).

```text
BSD 3-Clause License

Copyright (c) 2026, The University of Texas at Austin
All rights reserved.

Redistribution and use in source and binary forms, with or without
modification, are permitted provided that the following conditions are met:

1. Redistributions of source code must retain the above copyright notice, this
   list of conditions and the following disclaimer.

2. Redistributions in binary form must reproduce the above copyright notice,
   this list of conditions and the following disclaimer in the documentation
   and/or other materials provided with the distribution.

3. Neither the name of the copyright holder nor the names of its
   contributors may be used to endorse or promote products derived from
   this software without specific prior written permission.

THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS"
AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE
IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE ARE
DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT HOLDER OR CONTRIBUTORS BE LIABLE
FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL
DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR
SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER
CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY,
OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE
OF THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.
```

## 2. fema-ffrd/rashdf

- **Project:** [`fema-ffrd/rashdf`](https://github.com/fema-ffrd/rashdf) (FEMA Future of Flood Risk Data)
- **License:** MIT (`LICENSE`, upstream commit `78a5992ae49af214fb3d90887cff5d369f46e1b3`)
- **Adapted in:** `ras_commander/hdf/`. Code was incorporated, revised, adapted, and extended in the RAS Commander HDF classes where noted in the affected source files.

```text
MIT License

Copyright (c) 2024 fema-ffrd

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
```

## 3. pyHMT2D

- **Project:** [`psu-efd/pyHMT2D`](https://github.com/psu-efd/pyHMT2D/)
- **Author:** Xiaofeng Liu, Ph.D., P.E., Department of Civil and Environmental Engineering, Penn State University
- **License:** MIT (`LICENSE`, upstream commit `57645ff7af3321a54998f9acb29aa4281380f8e8`)
- **Adapted in:** HDF utilities in `ras_commander/hdf/`, adapted from the HEC-RAS 2D data handling functions in `pyHMT2D/Hydraulic_Models_Data/RAS_2D/RAS_2D_Data.py`.

```text
Copyright (c) 2026 Xiaofeng Liu 

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the ``Software''), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions: 

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED ``AS IS'', WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## 4. pydsstools

- **Project:** [`gyanz/pydsstools`](https://github.com/gyanz/pydsstools)
- **Author:** Gyan Basyal
- **License:** MIT (`LICENSE`, upstream commit `eb619317276c4ee00066c2404307019c9832bc4a`)
- **Relationship:** Architecture and design reference for the `RasDss` module in `ras_commander/dss/`: cross-version DSS6/DSS7 support philosophy, HEC epoch time conversion pattern, catalog-based lazy loading design, and `TimeSeriesContainer` wrapping. `pydsstools` is also an optional dependency of the `dss-native` extra; its license is then carried by the installed package.

```text
MIT License

Copyright (c) 2018 Gyan Basyal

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
```

## 5. rivia

- **Project:** [`gyanz/rivia`](https://github.com/gyanz/rivia)
- **Authors:** Gyan Basyal; WEST Consultants, Inc.
- **License:** **Apache-2.0** (`LICENSE` and `NOTICE`, upstream commit `a7b9a211b62df5ef45d58154489935fe09a0c5ad`). `rivia` is not MIT-licensed.
- **Relationship:** `rivia` is the source of the `StoreAllMaps` approach implemented in the RAS Commander `RasProcess` module, and its spatial, profile, velocity, and flow query functions provided the conceptual basis for `HdfResultsQuery`.
- **Permission:** The `rivia` author, Gyan Basyal, has granted explicit permission to RAS Commander for this use. RAS Commander's own modifications are original RAS Commander code and are released under the RAS Commander MIT license; the Apache-2.0 license text and the upstream `NOTICE` are reproduced below and apply to any `rivia`-derived material.

### 5.1 rivia NOTICE (verbatim)

```text
raspy
Copyright 2025 Gyan Basyal and WEST Consultants, Inc.

This product was developed by Gyan Basyal at WEST Consultants, Inc.
(https://www.westconsultants.com) and is licensed under the Apache
License, Version 2.0.

---

This software includes algorithms reverse-engineered from HEC-RAS,
a hydraulic modeling program developed by the U.S. Army Corps of
Engineers Hydrologic Engineering Center (HEC), which is in the
public domain.
```

### 5.2 rivia LICENSE (Apache License, Version 2.0, verbatim)

```text
                                 Apache License
                           Version 2.0, January 2004
                        http://www.apache.org/licenses/

   TERMS AND CONDITIONS FOR USE, REPRODUCTION, AND DISTRIBUTION

   1. Definitions.

      "License" shall mean the terms and conditions for use, reproduction,
      and distribution as defined by Sections 1 through 9 of this document.

      "Licensor" shall mean the copyright owner or entity authorized by
      the copyright owner that is granting the License.

      "Legal Entity" shall mean the union of the acting entity and all
      other entities that control, are controlled by, or are under common
      control with that entity. For the purposes of this definition,
      "control" means (i) the power, direct or indirect, to cause the
      direction or management of such entity, whether by contract or
      otherwise, or (ii) ownership of fifty percent (50%) or more of the
      outstanding shares, or (iii) beneficial ownership of such entity.

      "You" (or "Your") shall mean an individual or Legal Entity
      exercising permissions granted by this License.

      "Source" form shall mean the preferred form for making modifications,
      including but not limited to software source code, documentation
      source, and configuration files.

      "Object" form shall mean any form resulting from mechanical
      transformation or translation of a Source form, including but
      not limited to compiled object code, generated documentation,
      and conversions to other media types.

      "Work" shall mean the work of authorship made available under
      the License, as indicated by a copyright notice that is included in
      or attached to the work (an example is provided in the Appendix below).

      "Derivative Works" shall mean any work, whether in Source or Object
      form, that is based on (or derived from) the Work and for which the
      editorial revisions, annotations, elaborations, or other modifications
      represent, as a whole, an original work of authorship. For the purposes
      of this License, Derivative Works shall not include works that remain
      separable from, or merely link (or bind by name) to the interfaces of,
      the Work and Derivative Works thereof.

      "Contribution" shall mean, as submitted to the Licensor for inclusion
      in the Work by the copyright owner or by an individual or Legal Entity
      authorized to submit on behalf of the copyright owner. For the purposes
      of this definition, "submit" means any form of electronic, verbal, or
      written communication sent to the Licensor or its representatives,
      including but not limited to communication on electronic mailing lists,
      source code control systems, and issue tracking systems that are managed
      by, or on behalf of, the Licensor for the purpose of discussing and
      improving the Work, but excluding communication that is conspicuously
      marked or designated in writing by the copyright owner as "Not a
      Contribution."

      "Contributor" shall mean Licensor and any Legal Entity on behalf of
      whom a Contribution has been received by the Licensor and added to the
      Work.

   2. Grant of Copyright License. Subject to the terms and conditions of
      this License, each Contributor hereby grants to You a perpetual,
      worldwide, non-exclusive, no-charge, royalty-free, irrevocable
      copyright license to reproduce, prepare Derivative Works of,
      publicly display, publicly perform, sublicense, and distribute the
      Work and such Derivative Works in Source or Object form.

   3. Grant of Patent License. Subject to the terms and conditions of
      this License, each Contributor hereby grants to You a perpetual,
      worldwide, non-exclusive, no-charge, royalty-free, irrevocable
      (except as stated in this section) patent license to make, have made,
      use, offer to sell, sell, import, and otherwise transfer the Work,
      where such license applies only to those patent claims licensable
      by such Contributor that are necessarily infringed by their
      Contribution(s) alone or by combination of their Contribution(s)
      with the Work to which such Contribution(s) was submitted. If You
      institute patent litigation against any entity (including a cross-claim
      or counterclaim in a lawsuit) alleging that the Work or a Contribution
      incorporated within the Work constitutes direct or contributory patent
      infringement, then any patent licenses granted to You under this
      License for that Work shall terminate as of the date such litigation
      is filed.

   4. Redistribution. You may reproduce and distribute copies of the
      Work or Derivative Works thereof in any medium, with or without
      modifications, and in Source or Object form, provided that You
      meet the following conditions:

      (a) You must give any other recipients of the Work or Derivative
          Works a copy of this License; and

      (b) You must cause any modified files to carry prominent notices
          stating that You changed the files; and

      (c) You must retain, in the Source form of any Derivative Works
          that You distribute, all copyright, patent, trademark, and
          attribution notices from the Source form of the Work,
          excluding those notices that do not pertain to any part of
          the Derivative Works; and

      (d) If the Work includes a "NOTICE" text file as part of its
          distribution, You must include a readable copy of the
          attribution notices contained within such NOTICE file, in
          at least one of the following places: within a NOTICE text
          file distributed as part of the Derivative Works; within
          the Source form or documentation, if provided along with the
          Derivative Works; or, within a display generated by the
          Derivative Works, if and wherever such third-party notices
          normally appear. The contents of the NOTICE file are for
          informational purposes only and do not modify the License.
          You may add Your own attribution notices within Derivative
          Works that You distribute, alongside or as an addendum to
          the NOTICE text from the Work, provided that such additional
          attribution notices cannot be construed as modifying the
          License.

      You may add Your own license statement for Your modifications and
      may provide additional grant of rights to use, copy, modify, merge,
      publish, distribute, sublicense, and/or sell copies of the
      Derivative Works, and to permit persons to whom the Derivative Works
      is furnished to do so.

   5. Submission of Contributions. Unless You explicitly state otherwise,
      any Contribution intentionally submitted for inclusion in the Work
      by You to the Licensor shall be under the terms and conditions of
      this License, without any additional terms or conditions.
      Notwithstanding the above, nothing herein shall supersede or modify
      the terms of any separate license agreement you may have executed
      with Licensor regarding such Contributions.

   6. Trademarks. This License does not grant permission to use the trade
      names, trademarks, service marks, or product names of the Licensor,
      except as required for reasonable and customary use in describing the
      origin of the Work and reproducing the content of the NOTICE file.

   7. Disclaimer of Warranty. Unless required by applicable law or
      agreed to in writing, Licensor provides the Work (and each
      Contributor provides its Contributions) on an "AS IS" BASIS,
      WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or
      implied, including, without limitation, any warranties or conditions
      of TITLE, NON-INFRINGEMENT, MERCHANTABILITY, or FITNESS FOR A
      PARTICULAR PURPOSE. You are solely responsible for determining the
      appropriateness of using or reproducing the Work and assume any
      risks associated with Your exercise of permissions under this License.

   8. Limitation of Liability. In no event and under no legal theory,
      whether in tort (including negligence), contract, or otherwise,
      unless required by applicable law (such as deliberate and grossly
      negligent acts) or agreed to in writing, shall any Contributor be
      liable to You for damages, including any direct, indirect, special,
      incidental, or exemplary damages of any character arising as a
      result of this License or out of the use or inability to use the
      Work (including but not limited to damages for loss of goodwill,
      work stoppage, computer failure or malfunction, or all other
      commercial damages or losses), even if such Contributor has been
      advised of the possibility of such damages.

   9. Accepting Warranty or Liability. While redistributing the Work or
      Derivative Works thereof, You may choose to offer, and charge a fee
      for, acceptance of support, warranty, indemnity, or other liability
      obligations and/or rights consistent with this License. However, in
      accepting such obligations, You may offer such obligations only on
      Your own behalf and on Your sole responsibility, not on behalf of
      any other Contributor, and only if You agree to indemnify, defend,
      and hold each Contributor harmless for any liability incurred by,
      or claims asserted against, such Contributor by reason of your
      accepting any such warranty or additional liability.

   END OF TERMS AND CONDITIONS

   Copyright 2025 Gyan Basyal and WEST Consultants, Inc.

   Licensed under the Apache License, Version 2.0 (the "License");
   you may not use this file except in compliance with the License.
   You may obtain a copy of the License at

       http://www.apache.org/licenses/LICENSE-2.0

   Unless required by applicable law or agreed to in writing, software
   distributed under the License is distributed on an "AS IS" BASIS,
   WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or
   implied. See the License for the specific language governing
   permissions and limitations under the License.
```

## 6. dssrip2

- **Project:** [`mkoohafkan/dssrip2`](https://github.com/mkoohafkan/dssrip2), an R package for reading and writing HEC-DSS files
- **Authors:** Michael Koohafkan and the dssrip2 authors
- **License:** MIT (`LICENSE.md`, upstream commit `0c6911207ce54ba0651fbf44699f7b5c9fc0aa9b`). The upstream `LICENSE` file is the CRAN stub (`YEAR` and `COPYRIGHT HOLDER` only); the full text below is from `LICENSE.md`.
- **Adapted in:** `ras_commander/dss/_hec_monolith.py`. The dssrip2 HEC Monolith dependency table (`requirements.yaml`: Maven artifact specifications) and its platform-specific native library handling and download/cache approach were replicated for the Python implementation.

```text
# MIT License

Copyright (c) 2023 dssrip2 authors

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
```

## 7. FunkShuns

- **Project:** [`funkshuns`](https://pypi.org/project/funkshuns/) by Sean Micek (PyPI release 0.1.2)
- **Adapted in:** `ras_commander/RasUtils.py`. The `unByte` helper of `funkshuns.funkshuns` is adapted as `RasUtils.decode_byte_strings`.
- **License status:** `funkshuns 0.1.2` on PyPI carries no separate license file; neither the source distribution nor the wheel contains one, and the release declares no license. No license text can therefore be reproduced.
- **Permission:** The `funkshuns` author has granted explicit permission to RAS Commander to adapt and redistribute this helper under RAS Commander's MIT license. Sean Micek's `funkshuns`, `TXTure`, and `RASmatazz` libraries also provided inspiration, code examples, and utility functions that were adapted with LLM assistance; see the README [Acknowledgments](README.md#acknowledgments).

---

## Maintainer and attribution

RAS Commander is created and maintained by William M. Katzenmeyer, P.E.,
C.F.M. (ORCID [0009-0009-3288-8204](https://orcid.org/0009-0009-3288-8204)),
CLB Engineering Corporation.
