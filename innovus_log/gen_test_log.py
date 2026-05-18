#!/usr/bin/env python3
"""Reconstruct innovus_log/test.log from the photographed GVIM screenshots.

The photos show a real Innovus place run (test.log, lines 1..1396). They
capture the banner, license block, <CMD> echoes, a headline IMPIMEX-4022
ERROR, and a long LEF/library-loading phase with several message classes
that each repeat until they hit the message-display-limit (20) and trip an
EMS-27 'exceeded the current message display limit' notice. We rebuild a
faithful ~1400-line log with the same message IDs, severities, ordering and
repetition so the logbuster pipeline gets exercised the way it would on the
operator's real file.
"""

LEFDIR = ("/user/ai5pd5/WS/w_cam/harish.h_AI5_ws_7/IMPLEMENTATION/AI5/SOC/"
          "w_cam/innovus/LAYOUT/PNR_ML4DEVO2_3.12partn_fp3_run2_nmodi/"
          "DBS/init.enc.dat/libs/lef")
LIBDIR = ("/user/ai5dk/lib/DKIT/sf2a_sc_sch168_st0v1000_5035353_flk_FE-"
          "Liberty_sec260130_0109/LIBERTY/sf2a_sc_sch168c48")
out: list[str] = []


def emit(s: str = "") -> None:
    out.append(s)


def block_limit(msgid: str, line_factory, n: int = 27,
                 trailer_lines=None) -> None:
    """Emit n copies of a repeated message then the EMS-27 limit notice
    (Innovus shows the first 20, then warns once that the id is capped)."""
    for i in range(n):
        for ln in line_factory(i):
            emit(ln)
    emit(f"**WARN: (EMS-27):    Message ({msgid}) has exceeded the current "
         f"message display limit of 20.")
    emit("To increase the message display limit, refer to the product "
         "command reference manual.")
    if trailer_lines:
        for ln in trailer_lines:
            emit(ln)


# ---- banner / license -------------------------------------------------
emit()
emit("Cadence Innovus(TM) Implementation System.")
emit("Copyright 2025 Cadence Design Systems, Inc. All rights reserved "
     "worldwide.")
emit()
emit("Version:\tv25.12-s079_1, built Thu Apr 16 00:14:22 PDT 2025")
emit("Options:\t-nowin -init ./FF/INNOVUS/run_place.tcl")
emit("Date:\t\tThu Apr 16 00:20:47 2025")
emit("Host:\t\tdspr0873 (x86_64 w/Linux 4.18.0-513.el8.x86_64) "
     "(8cores*16cpus*Intel(R) Xeon(R) Gold 6434 23040KB)")
emit("OS:\t\tRed Hat Enterprise Linux 8.6 (8cores*16cpus*Intel(R) Xeon(R) "
     "Gold 6434 23040KB)")
emit("LSF:\t\tInteractive job 925110 from queue \"pmtmed\" on 16 cpus with "
     "-R \"select[(osversion=='RHEL8.10'||osversion=='RHEL8.6')] "
     "rusage[mem=200000:duration=1] span[hosts=1]\"")
emit()
emit("License:")
emit("\t\t[00:20:47.386924] Configuring license 5280@licvu1320,"
     "5280@licvu1520,5280@licvu1720,5280@licvu1911,5280@licvu2011,"
     "5280@licvu2111,5280@licvu1302,5280@licvu1502,5280@licvu1702,"
     "5280@licvu1301,5280@licvu1701")
emit()
emit("\t\tinvs\tInnovus Implementation System\tINVS100 25.1")
emit("\t\tInnovus license timeout is activated.")
emit("\t\t8 CPU jobs allowed with the current license(s). Use "
     "setMultiCpuUsage to set your required CPU count.")
emit()
emit("**Info: Common UI will be the default UI for innovus in the next "
     "major release. Please use -legacy_ui when invoking innovus if you "
     "wish to continue to use legacy UI.")
emit("The soft stacksize limit is either up to the hard limit or larger "
     "than 0.2% of RAM. No change is needed.")
emit("Info: Process UID = 392085 / 81880e0d-2b0d-4748-84a0-22008dafcb7f / "
     "yYFknyiUyH")
emit()
emit("**INFO:  MMMC transition support version v31-84 ")
emit()
emit("<CMD> set_global _enable_mmmc_by_default_flow      $CTE::mmmc_default")
emit("<CMD> suppressMessage ENCEXT-2799")
emit("<CMD> getVersion")
emit("[INFO] Loading Pegasus 24.13 fill procedures")
emit("**WARN: Tk package not loaded. The Pegasus fill DRC monitor is "
     "disabled.")
emit('Sourcing file "./FF/INNOVUS/run_place.tcl" ...')
emit("source ./FF/INNOVUS/run_place.tcl")
emit("<CMD> define_proc_arguments SaveDesign -info {SEC_INFO: saveDesign "
     "with extra functions} -define_args {")
emit('{filename            "file name" filename string required}')
for opt, desc in [
    ("-absoluteLibPath", '"" ""'), ("-relativePath", '"" ""'),
    ("-tcon", '"" ""'),
    ("-tgz", '"Make design data a tar ball" ""'),
    ("-cellview", '"" {<libname> <cellname> <viewname>}'),
    ("-def", '"" ""'), ("-verilog", '"" ""'),
    ("-enc", '"" encFileName'), ("-excludeUnusedInst", '"" ""'),
    ("-hier", '"" ""'), ("-netlist", '"" ""'),
    ("-nocompress", '"" ""'), ("-rc", '"" ""'),
    ("-timingGraph", '"" ""'), ("-view", '"" viewname'),
]:
    kind = "string" if "viewname" in desc or "FileName" in desc \
        or "libname" in desc else "boolean"
    emit(f'{{"{opt}"   {desc} {kind} optional}}')
emit('{"-override"          "Not make backup design data" "" boolean '
     'optional}}')
emit("<CMD> define_proc_arguments clock_info -info {List up the clock "
     "info} -define_args {")
emit('{-view "reporting view. default is view_wst_tiv_func" "view_list" '
     'string optional}')
emit('{-print "writing output file. default is screen only" "outfile '
     'name" string optional}')
emit("}")
emit("<CMD> setDistributeHost -timeOut 10000 -local")
emit("The timeout for a remote job to respond is 10000 seconds.")
emit("Submit command for task runs will be: local")
emit("<CMD> setMultiCpuUsage -reset")
emit("The timeout for a remote job to respond is 3600 seconds.")
emit("Submit command for task runs will be: local")
emit("<CMD> setMultiCpuUsage -localCpu 16")
emit("Warning: init_remove_assigns is obsolete and will be retired "
     "starting in release Innovus 22.1. Please use init_no_new_assigns "
     "instead.")
emit("<CMD> set init_remove_assigns 1")
emit("<CMD> set restore_db_file_check 0")
emit("<CMD> restoreDesign DBS/init.enc.dat w_cam")
emit("#% Begin load design ... (date=04/16 00:21:15, mem=1924.9M)")

# ---- beta-feature warnings -------------------------------------------
for feat in ("invsEnableFastPGRoute", "socv"):
    emit(f"**WARN: (IMPSYC-881):   You have enabled beta feature {feat}. "
         "Usage")
    emit("and support of this beta feature are subject to prior agreement "
         "with Cadence.")
    emit("In addition, Cadence assumes you understand the feature "
         "limitations and")
    emit("expected results.")
    emit("Contact your Cadence representative if you have any questions.")
    emit("If you have turned on this feature by mistake, you can turn it "
         "off by")
    emit(f"resetting the {feat} variable to 0, via")
    emit(f'"setBetaFeature {feat} 0 ".')
emit("INFO: You have enabled a new technology with 'socv'. You are "
     "encouraged to qualify and make sure it meets your needs before "
     "deploying it widely. Final production licensing of this feature is "
     "subject to change.")
emit("Warning: init_remove_assigns is obsolete and will be retired "
     "starting in release Innovus 22.1. Please use init_no_new_assigns "
     "instead.")
emit("Loading design 'w_cam' saved by 'Innovus' '25.12-s079_1' on 'Wed "
     "Mar 25 04:59:08 2026'.")

# ---- headline error --------------------------------------------------
emit("**ERROR: (IMPIMEX-4022):    restore_db_file_check is set to 0. It "
     "is forbidden to load the modified design when binary constraints "
     "enabled and DB file integrity will not be checked. File "
     "/user/ai5pd5/WS/w_cam/harish.h_AI5_ws_7/IMPLEMENTATION/AI5/SOC/"
     "w_cam/innovus/LAYOUT/PNR_ML4DEVO2_3.12partn_fp3_run2_nmodi/DBS/"
     "init.enc.dat/viewDefinition.tcl has been manually modified, "
     "unexpected problems or even crash is possibly to be seen later in "
     "the flow.")
emit("% Begin Load MMMC data ... (date=04/16 00:21:30, mem=1931.5M)")
emit("% End Load MMMC data ... (date=04/16 00:21:33, total "
     "cpu=0:00:00.2, real=0:00:03.0, peak res=1933.4M, current "
     "mem=1933.4M)")
emit("125c_sigrcmax m40c_sigcmax 125c_sigcmin")
emit()
emit(f"Loading LEF file {LEFDIR}/sf2a_tech_16M_5Mx_1Fx_6Dx_2Hx_2Iz_LB_"
     "3MIM.big.die.lef ...")
emit("## Process: 3            (AutoDetect)")
emit("## Node: SF2            (TLEF Set)")
emit()
emit(f"Loading LEF file {LEFDIR}/sf2a_gpio_lib_1p2v_st0_16M_5Mx_1Fx_6Dx_"
     "2Hx_2Iz_LB.flip.lef ...")
emit("Set DBUPerIGU to M2 pitch 128.")
emit("[00:21:34.060889] Periodic Lic check successful")
emit("[00:21:34.585211] Feature usage summary:")
emit("[00:21:34.585211] Innovus_Impl_System")
emit("[00:21:34.585211] Innovus_2nm_GAA_Opt")
emit('(#162) This command "restoreDesign DBS/init.enc.dat w_cam" '
     "required an extra checkout of license invs_2nm_gaa.")
emit("Additional license(s) checked out: 1 'invs_2nm_gaa' "
     "(Innovus_2nm_GAA_Opt; INVS02G; 25.1) license(s)")
emit("**WARN: Cannot find replaced techsite name sf2a_sc_sch138_c48")

# ---- IMPLF-21 non-orthogonal polygon ---------------------------------
for corner, pt in (("PCORNER_12", "(44.0000, 72.3780)"),
                    ("PCORNER_18", "(48.0000, 74.0710)")):
    emit(f"**WARN: (IMPLF-21):    The MACRO '{corner}' has a non-orthogonal "
         f"polygon on the OVERLAP layer at the point {pt}. Only orthogonal "
         "shapes are allowed for the OVERLAP layer. Polygons with "
         "non-orthogonal edges will use an orthogonal stair step of "
         "edge_length/NONRECT_STEPS (10) to approximate the shape. You "
         "should modify the polygon to use orthogonal edges to avoid this "
         "warning and approximation.")
    emit(f"Loading LEF file {LEFDIR}/sf_promise0216f_sf2a_ch138.pre.lef ...")
    emit()

for name in ("dwc_c20mp_pma_x2_ns", "dwc_mipi_cdphy2_core_rx_2l2t_ns"):
    emit(f"Loading LEF file {LEFDIR}/{name}.lef ...")
    emit(f"**WARN: (IMPLF-58): MACRO '{name}' has been found in the "
         "database. Its content except DENSITY and PIN ANTENNA* data, "
         "and certain properties, will be ignored.")
    emit("Review the LEF files specified in the init_lef_file variable "
         "and remove redundant definitions.")
    emit("Type 'man IMPLF-58' for more detail.")
    emit()

for lib in ("dwc_pcie6_cm_serdes_top_ns", "dwc_pcie6_txrx_top_ns"):
    emit(f"Loading LEF file {LEFDIR}/{lib}.lef ...")
    emit("**WARN: (IMPLF-119):    LAYER 'OVERLAP' has been found in the "
         "database. Its content except ANTENNA* data will be ignored.")
    emit("Review the LEF files specified in the init_lef_file variable "
         "and remove redundant definitions.")
    emit("Type 'man IMPLF-119' for more detail.")
    emit()
    emit(f"Loading LEF file {LEFDIR}/{lib}_merged.lef ...")
    emit(f"**WARN: (IMPLF-58): MACRO '{lib}' has been found in the "
         "database. Its content except DENSITY and PIN ANTENNA* data, "
         "and certain properties, will be ignored.")
    emit("Type 'man IMPLF-58' for more detail.")
    emit()

# ---- IMPLF-213 mask value ignored (repeated -> EMS-27) ---------------
emit(f"Loading LEF file {LEFDIR}/dwc_lpddr5xphy_pclk_rptx1.lef ...")
block_limit(
    "IMPLF-213",
    lambda i: [
        "**ERROR: (IMPLF-213):    The mask value '3' in MASK attribute in "
        "RECT on layer 'F6' in OBS in macro 'dwc_lpddr5xphy_pclk_rptx1' "
        "is ignored because either the layer has no MASK statement "
        "defined or the value is out of the range of the mask number on "
        "that layer.",
        "Type 'man IMPLF-213' for more detail.",
    ],
)
emit()

# ---- IMPLF-58 merged macros (repeated -> EMS-27) ---------------------
emit(f"Loading LEF file {LEFDIR}/dwc_lpddr5xphy_repeater_cells_merged.lef "
     "...")
_decaps = ["decapvdd2h_ld_x2_ew", "decapvdd2h_ld_x3_ew",
           "decapvdd2h_x2_ew", "decapvdd2h_x3_ew", "decapvdd_hd_x2_ew",
           "decapvdd_hd_x3_ew", "decapvdd_ld_x2_ew", "decapvdd_ld_x3_ew",
           "decapvdd_x2_ew"]
emit(f"Loading LEF file {LEFDIR}/dwc_lpddr5xphy_utility_blocks_merged.lef "
     "...")
block_limit(
    "IMPLF-58",
    lambda i: [
        f"**WARN: (IMPLF-58): MACRO 'dwc_lpddr5xphy_{_decaps[i % len(_decaps)]}' "
        "has been found in the database. Its content except DENSITY and "
        "PIN ANTENNA* data, and certain properties, will be ignored.",
        "Review the LEF files specified in the init_lef_file variable and "
        "remove redundant definitions.",
        "Type 'man IMPLF-58' for more detail.",
    ],
)
emit()
for nm in ("dwc_lpddr5xphy_utility_cells", "dwc_lpddr5xphyzcal_top_ew"):
    emit(f"Loading LEF file {LEFDIR}/{nm}.lef ...")
    emit()
    emit(f"Loading LEF file {LEFDIR}/{nm}_merged.lef ...")
    emit()

# ---- bulk LEF loading + LEFPARS-2001 ---------------------------------
_stdcells = [
    "sf2a_sc_sch168c48_cdk5mx1fx5dx_lvtl03", "sf2a_esd_sch168c48_cdm_rvtl03",
    "sf2a_sc_sch168c48_drlk_lvtrvtl03", "sf2a_sc_sch168c48_drlk_rvtl03",
    "sf2a_sc_sch168c48_drlk_slvtrvtl03", "sf2a_sc_sch168c48_dskh_lvtl03",
    "sf2a_sc_sch168c48_dskh_mvtl03", "sf2a_sc_sch168c48_flkhp_lvtl03",
    "sf2a_sc_sch168c48_flkhp_mvtl03", "sf2a_sc_sch168c48_flkhp_rvtl03",
    "sf2a_sc_sch168c48_flkh_lvtl03", "sf2a_sc_sch168c48_flkh_mvtl03",
    "sf2a_sc_sch168c48_flkh_rvtl03", "sf2a_sc_sch168c48_flkl_lvtl03",
    "sf2a_sc_sch168c48_flkl_mvtl03", "sf2a_sc_sch168c48_flkl_rvtl03",
    "sf2a_sc_sch168c48_flkp_lvtl03", "sf2a_sc_sch168c48_flk_mvtl03",
]
for i, cell in enumerate(_stdcells):
    emit(f"Loading LEF file {LEFDIR}/{cell}.lef ...")
    emit()
    if cell.endswith(("GD_22", "GD_23")) or i in (3, 9):
        emit("WARNING (LEFPARS-2001): No VERSION statement found, using "
             f"the default value 5.8. See file {LEFDIR}/{cell}.lef at "
             f"line {200 + i * 40}.")
        emit()

# ---- IMPLF-378 spacing for cell edge (repeated -> EMS-27) ------------
_pairs = [("NW8CPP", "NW8CPP"), ("NW8CPP", "NW9CPP"),
          ("NW8CPP", "NW10CPP"), ("NW8CPP", "NW11CPP"),
          ("NW9CPP", "NW9CPP"), ("NW9CPP", "NW10CPP")]
emit(f"Loading LEF file {LEFDIR}/sf2a_sc_sch168c48_flkp_rvtl03.lef ...")
block_limit(
    "IMPLF-378",
    lambda i: [
        f"**WARN: (IMPLF-378):    The spacing for cell edge type "
        f"'{_pairs[i % len(_pairs)][0]}' and '{_pairs[i % len(_pairs)][1]}' "
        "is already defined. The new definition is the same as the "
        "existing one so the new definition is ignored. Check all "
        "definitions in all LEF files to remove any duplicated "
        "definitions to avoid this warning message.",
    ],
)
emit()

# ---- IMPLF-474 spacing overwrite -------------------------------------
for cell in ("sf2a_sc_sch138c48_flkmxs_lvtl03",
             "sf2a_sc_sch138c48_flkmxs_rvtl03"):
    emit(f"Loading LEF file {LEFDIR}/{cell}.lef ...")
    emit()
for i, (a, b) in enumerate(_pairs[:5]):
    emit(f"**WARN: (IMPLF-474):    The spacing for cell edge type '{a}' "
         f"and '{b}' is already defined. It will be overwritten by the "
         f"new definition in LEF file '{LEFDIR}/sf2a_sc_sch138c48_flkp_"
         "lvtl03.lef'. If it's defined multiple times for the same pair "
         "of types and the definition is different, only the last one "
         "will be kept. Check all definitions in all LEF files to remove "
         "any incorrect definitions to avoid this warning message.")
for cell in ("sf2a_sc_sch138c48_flkp_lvtmtl03",
             "sf2a_sc_sch138c48_flkp_mvtl03"):
    emit(f"Loading LEF file {LEFDIR}/{cell}.lef ...")
    emit()

# ---- IMPLF-40 macro references undefined site (big ERROR block) ------
_ovls = ["FEOL_OVL186", "FEOL_OVL1", "FEOL_OVL4", "FEOL_OVL181",
         "FEOL_OVL187", "FEOL_OVL184", "FEOL_OVL5A", "FEOL_OVL10",
         "FEOL_OVL2", "FEOL_OVL5", "BEOL_OVL185", "BEOL_OVL188",
         "FEOL_OVL11", "BEOL_OVL6", "FEOL_OVL3", "FEOL_OVL183",
         "FEOL_OVL180"]
for i, ovl in enumerate(_ovls):
    emit(f"Loading LEF file {LEFDIR}/{ovl}_5106202.lef ...")
    emit(f"**ERROR: (IMPLF-40):    Macro '{ovl}_5106202' references a site "
         "'block_mstr' that has not been defined. The sites must be "
         "defined before they can be referenced from a macro. Review the "
         "LEF files specified in the init_lef_file variable to see if the "
         "site does not exist or is specified after the one that defines "
         "the macro.")
    emit("Type 'man IMPLF-40' for more detail.")

# ---- IMPLF-201 pins with no ANTENNADIFFAREA (repeated -> EMS-27) -----
emit(f"Loading LEF file {LEFDIR}/cameraTop.lef ...")
block_limit(
    "IMPLF-201",
    lambda i: [
        f"**WARN: (IMPLF-201):    Pin 'apb_prdata[{88 - i}]' in macro "
        "'cameraTop' has no ANTENNADIFFAREA value defined. The library "
        "data is incomplete and some process antenna rules will not be "
        "checked correctly.",
        "Type 'man IMPLF-201' for more detail.",
    ],
)

# ---- view definition / timing library reading ------------------------
emit(f"Loading view definition file from {LEFDIR}/../viewDefinition.tcl")
emit("## Process: 3            (AutoDetect)")
emit("## Node: SF2            (TLEF Set)")
emit("Starting library reading in 'Multi-threaded flow' (with '16' "
     "threads)")
emit("Reading sspg_0p6300v_125c_sigrcmax_lib_set timing library "
     f"{LEFDIR}/../viewDefinition.tcl")

# ---- TECHLIB-1483 bus pin timing (repeated) --------------------------
_buspins = [("M_AXI_AWSIZE", 5, 4), ("M_AXI_AWLEN", 9, 9),
            ("M_AXI_AWSID", 11, 11), ("S0_AXI_ARADDR", 20, 39),
            ("S0_AXI_AWADDR", 20, 39)]
for i, (bus, a, b) in enumerate(_buspins):
    emit(f"**WARN: (TECHLIB-1483): The library attribute 'timing' is "
         f"defined for bus pin {bus}[{a}] but missing for bus pin "
         f"{bus}[{b}] of cell cameraTop. For consistency, this attribute "
         "should be defined for all pins of the bus/bundle group. (File "
         f"{LIBDIR}_FE-Liberty/cameraTop_view.lib, Line {188273 + i * 911})")

# ---- TECHLIB-1366 vector group missing (ERROR block) -----------------
for i in range(16):
    emit("**ERROR: (TECHLIB-1366):    All combinations of "
         "input_net_transition and total_output_net_capacitance in "
         "vector group(s) of ccsn_first_stage output_voltage_rise are "
         "not defined. The definition for (0.029534, 0.169333 ) and "
         "(0.014767, 0.033867 ) vector group(s) is missing on pin "
         "'cm_ana_ref_repeat_clk_sel_i[0]' and cell "
         "dwc_pcie6_cm_serdes_top_ns. The group will be ignored. (File "
         f"{LIBDIR}/dwc_pcie6_cm_serdes_top_ns_ss0p63v125c_0p63_"
         f"SigRCmaxDP_ErPlus_GlobalRvia_pg.lib.gz, Line {5348 + i * 174})")

# ---- TECHLIB-1321 / 1395 / 1398 / 1435 (repeated -> EMS-27) ----------
emit("Reading sspg_0p6300v_125c_sigrcmax_lib_set timing library "
     f"{LIBDIR}_flkl_lvtl03.lib.gz")
block_limit(
    "TECHLIB-1321",
    lambda i: [
        "**WARN: (TECHLIB-1321): The attribute 'related_ccb_node' is not "
        f"specified in the group 'input_ccb' on pin 'S{i % 2}' of cell "
        f"'MXIT{2 + i % 4}_D{1 + i % 2}_N1_MVTL03_SCH168C48'. (File "
        f"{LIBDIR}_flkl_mvtl03.lib.gz, Line {10684704 + i})",
    ],
)
emit(f"Read 568 cells in library sf2a_sc_sch168c48_flkl_lvtl03")
emit("Reading sspg_0p6300v_125c_sigrcmax_lib_set timing library "
     f"{LIBDIR}_flkl_rvtl03.lib.gz")
block_limit(
    "TECHLIB-1435",
    lambda i: [
        "**WARN: (TECHLIB-1435): The dc_current values are not "
        "monotonically decreasing in the range '-0.0309104992' to "
        "'-0.0368914016' for 'input_voltage' '0.504000' for dc_current "
        f"table defined in pin 'BN' and cell 'NOR2XB_D6_N4_MVTL03_"
        "SCH168C48'. The absolute threshold used is 0.000007 calculated "
        f"from max_current 0.074917. (File {LIBDIR}_flkh_mvtl03.lib.gz, "
        f"Line {19894839 + i})",
    ],
)
emit("Read 656 cells in library sf2a_sc_sch168c48_flkl_rvtl03")
for vt in ("flkp_lvtl03", "flkp_mvtl03", "flkp_rvtl03", "flk_mvtl03",
           "flk_lvtl03", "flk_slvtl03"):
    emit("Reading sspg_0p6300v_125c_sigrcmax_lib_set timing library "
         f"{LIBDIR}_{vt}.lib.gz")
    emit(f"**WARN: (TECHLIB-1395): The library level attribute(s) "
         "receiver_capacitance_rise_threshold_pct or(and) "
         "receiver_capacitance_fall_threshold_pct are defined in library "
         "but the library has no 'receiver_capacitance_rise' and "
         f"'receiver_capacitance_fall' groups. (File {LIBDIR}_{vt}."
         "lib.gz, Line 64)")
    emit(f"Read 154 cells in library sf2a_sc_sch168c48_{vt}")
for cell, val, ig in (("OAI222_D2_N2_MVTL03_SCH168C48", "0.908728", "3"),
                      ("OAI222_D2_N1_MVTL03_SCH168C48", "2.050110", "2"),
                      ("AOI23_D3_F3_RVTL03_SCH168C48", "1.016440", "2"),
                      ("INV_D3_F4_RVTL03_SCH168C48", "0.439221", "8")):
    emit("**WARN: (TECHLIB-1398): The 'output_current_rise' waveform "
         f"specified in cell '{cell}' has very long tail with time value "
         f"reaching '{val}'. The last '{ig}' points in waveform will be "
         "ignored and tool will complete the waveform using extrapolation "
         f"for timing analysis. (File {LIBDIR}_flk_mvtl03.lib.gz, Line "
         "72221733)")
    emit(f"Read 3337 cells in library sf2a_sc_sch168c48_flk_mvtl03")

# ---- final timing-library read pass ----------------------------------
for lib in ("dwc_lpddr5xphydx5_top_ew", "dwc_lpddr5xphyckx2_top_ew",
            "dwc_lpddr5xphymaster_top_ew", "dwc_lpddr5xphyzcal_top_ew",
            "dwc_lpddr5xphycmosx2_top_ew", "dwc_lpddr5xphydx4_top_ew",
            "dwc_mip1_mphy_type1_g5_pma_2tx_2rx_ns", "sf_add0201x_sf2a",
            "dwc_sensors_ag2_dts2", "dwc_sensors_ag2_pd_cptslst0_sf2a",
            "dwc_sensors_ag2_vm_sssf2a", "ABI_S2A_WRPLL_22",
            "ABI_S2A_RXD_22", "sf2a_cdm_b2b", "sf2a_power_efuse_t18"):
    emit("Reading sspg_0p6300v_125c_sigrcmax_lib_set timing library "
         f"/user/ai5dk/lib/DKIT/{lib}_FE-Liberty/{lib}_ss0p63v125c_"
         "SigRCmaxDP_ErPlus_GlobalRvia_pg.lib.gz")
    emit("**WARN: (TECHLIB-1483): The library attribute 'timing' is "
         f"defined for bus pin RxDatT[7] but missing for bus pin "
         f"RxDatC[7] of cell {lib}. For consistency, this attribute "
         "should be defined for all pins of the bus/bundle group. (File "
         f"/user/ai5dk/lib/DKIT/{lib}_FE-Liberty.lib.gz, Line 207918)")
    emit(f"Read 1 cells in library {lib}")
emit("[00:38:11.221544] Periodic Lic check successful")
emit("#% End load design ... (date=04/16 00:38:12, mem=14820.3M)")

with open("test.log", "w") as f:
    f.write("\n".join(out) + "\n")
print(f"wrote test.log ({len(out)} lines)")
