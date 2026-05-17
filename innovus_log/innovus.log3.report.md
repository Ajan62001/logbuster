# Log Analysis Report

**File:** innovus_log/innovus.log3
**Tool:** innovus 16.12-s051_1
**Run date:** 2026-05-16T11:11:23
**Stages detected:** init, floorplan, power_planning, placement, signoff, routing, cts
**Stages completed:** none/unknown
**Stages missing completion:** none/unknown

## Summary

- 0 high-confidence findings
- 2 medium-confidence findings
- 18 tentative findings
- 1 potential issues not investigated (budget exhausted)

## Medium Confidence Findings

### F-007: Route Type Configuration Issue
**Stage:** cts  
**Severity:** ERROR  
**Evidence:** lines 2312-2357

The error indicates that the 'route_type' property was set with an invalid value, leading to subsequent errors.

**Hypothesis:** The issue arises from setting the 'route_type' property with a non-existent or incorrectly formatted string 'default_route_type_nonleaf'.

**Suggested actions:**
1. Verify the existence and correct spelling of the route type object 'default_route_type_nonleaf'
2. Check the configuration file for any typos or incorrect values in the 'set_ccopt_property' command

**Knowledge base references:** none

---

### F-004: Placement Issues Causing Connectivity Errors
**Stage:** placement  
**Severity:** WARN  
**Evidence:** lines 486-511

The placement stage is encountering issues with unplaced terms and instances, leading to connectivity errors.

**Hypothesis:** Unplaced or uplaced instances are causing the connectivity issue due to nets having unplaced terms.

**Suggested actions:**
1. Review the placement results for any unplaced or uplaced instances.
2. Check the design constraints and ensure all required cells are properly placed.
3. Verify that there are no missing or incorrectly specified connections in the netlist.

**Knowledge base references:** none

---

## Tentative Findings

### F-002: Duplicate VIA definitions in LEF files
**Stage:** init  
**Severity:** ERROR  
**Evidence:** lines 60-107

The tool detected duplicate VIA definitions in your LEF files, leading to errors and warnings.

**Hypothesis:** There are duplicate VIA definitions in the LEF files used by Innovus, causing the tool to ignore the current definition.

**Suggested actions:**
1. Review the LEF files for duplicate VIA definitions 'M2_M1' and ensure they are unique.
2. Check if multiple LEF files contain the same VIA definitions and remove duplicates.

**Knowledge base references:** none

---

### F-011: Duplicate VIA definitions in LEF files
**Stage:** init  
**Severity:** ERROR  
**Evidence:** lines 60-107

The tool detected duplicate VIA definitions in your LEF files, which are causing errors and warnings.

**Hypothesis:** There are duplicate VIA definitions in the LEF files being used, leading to conflicts during database initialization.

**Suggested actions:**
1. Review the LEF files for any duplicate VIA definitions, especially 'M2_M1'.
2. Ensure that only one definition exists per VIA type across all LEF files.
3. Check for and remove any redundant or conflicting LEF file entries.

**Knowledge base references:** none
*(follow-up of F-002)*

---

### F-013: Duplicate VIA definitions in LEF files
**Stage:** init  
**Severity:** ERROR  
**Evidence:** lines 60-107

The tool detected duplicate VIA definitions in your LEF files, which are causing errors and warnings.

**Hypothesis:** There are duplicate VIA definitions for 'M2_M1' in the LEF files being used by Innovus.

**Suggested actions:**
1. Review the LEF files to ensure there are no duplicate VIA definitions for 'M2_M1'.
2. Check if any of the other layers (e.g., metal1, via, metal2) have similar issues.
3. Ensure that all LEF files are correctly specified and do not contain redundant information.

**Knowledge base references:** none
*(follow-up of F-003)*

---

### F-005: Layer Type Mismatch in Route Type Command
**Stage:** cts  
**Severity:** ERROR  
**Evidence:** lines 2312-2323

The error indicates that the layer type specified in the 'create_route_type' command does not exist in the design.

**Hypothesis:** The issue arises from a mismatch between the layer type used in the 'create_route_type' command and the layers defined in the design database.

**Suggested actions:**
1. Verify that all layer types specified in the 'create_route_type' command are correctly defined in the Innovus design database.
2. Check for typos or incorrect names in the layer type definitions within the 'create_route_type' command.

**Knowledge base references:** none

---

### F-006: Route Type Object Missing
**Stage:** cts  
**Severity:** ERROR  
**Evidence:** lines 2312-2341

The error indicates that 'default_route_type_nonleaf' is not a valid route type object in your design.

**Hypothesis:** 'default_route_type_nonleaf' was never defined or created in the design, leading to these errors.

**Suggested actions:**
1. Check if 'default_route_type_nonleaf' has been defined and added to the design before it is used in commands like 'create_route_type'.
2. Verify that all route type objects are correctly declared and referenced in your Innovus script.

**Knowledge base references:** none

---

### F-008: Invalid Layer Specified in Route Type
**Stage:** cts  
**Severity:** ERROR  
**Evidence:** lines 2312-2341

The error indicates that a specified layer for route type creation is invalid and does not match any objects in the design.

**Hypothesis:** The issue arises from an incorrect or non-existent layer name being used in the 'create_route_type' command.

**Suggested actions:**
1. Verify the layer names defined in your design to ensure they match the ones specified in the 'create_route_type' command.
2. Check for typos or case sensitivity issues with the layer name '-top_preferred_layer'.
3. Review the design and ensure all layers are correctly defined before running CTS.

**Knowledge base references:** none

---

### F-009: Route Type Definition Issue
**Stage:** cts  
**Severity:** ERROR  
**Evidence:** lines 2312-2357

The error indicates that 'default_route_type_nonleaf' is not a valid route type in your design.

**Hypothesis:** 'default_route_type_nonleaf' was not properly defined or referenced in the Innovus CTS stage, leading to an invalid value error.

**Suggested actions:**
1. Verify that 'default_route_type_nonleaf' is correctly defined in your design database and referenced in the relevant commands.
2. Check for typos or incorrect naming conventions in the route type definition.

**Knowledge base references:** none

---

### F-015: Invalid layer value in create_route_type command
**Stage:** cts  
**Severity:** ERROR  
**Evidence:** lines 2312-2341

The error indicates that the specified argument for -top_preferred_layer is invalid and does not match any design objects.

**Hypothesis:** The issue arises from an incorrect or non-existent layer name being passed to the create_route_type command.

**Suggested actions:**
1. Verify the layer names used in your design against those defined in Innovus.
2. Check for typos or incorrect naming conventions in the -top_preferred_layer argument.

**Knowledge base references:** none
*(follow-up of F-005)*

---

### F-016: Incorrect Layer Specified in Route Type Command
**Stage:** cts  
**Severity:** ERROR  
**Evidence:** lines 2312-2323

The error indicates that the specified layer for the route type command does not exist in the design.

**Hypothesis:** The issue arises from a non-existent or incorrectly specified layer name in the 'create_route_type' command.

**Suggested actions:**
1. Verify the existence of the layer name used in line 2312.
2. Check for typos or incorrect naming conventions in the layer specification.

**Knowledge base references:** none
*(follow-up of F-005)*

---

### F-017: Layer Type Mismatch in Route Type Command
**Stage:** cts  
**Severity:** ERROR  
**Evidence:** lines 2312-2323

The command 'create_route_type' is using an invalid layer type, causing syntax errors.

**Hypothesis:** The issue arises from a mismatch between the specified layer type and existing layers in the design database.

**Suggested actions:**
1. Verify that the layer types used in the 'create_route_type' command exist in your design database.
2. Check for typos or incorrect names in the layer specification on lines 2312-2324.

**Knowledge base references:** none
*(follow-up of F-006)*

---

### F-018: Route Type Object Not Found
**Stage:** cts  
**Severity:** ERROR  
**Evidence:** lines 2312-2341

The error indicates that 'default_route_type_nonleaf' is not a valid route type in your design.

**Hypothesis:** 'default_route_type_nonleaf' was likely misspelled or incorrectly referenced, leading to the error.

**Suggested actions:**
1. Verify that 'default_route_type_nonleaf' exists and is correctly spelled in your design.
2. Check for any typos or case sensitivity issues in the route type name.
3. Review the template definitions to ensure all required objects are properly defined.

**Knowledge base references:** none
*(follow-up of F-007)*

---

### F-019: Invalid Layer Specified in Route Type Command
**Stage:** cts  
**Severity:** ERROR  
**Evidence:** lines 2312-2323

The error indicates that a layer specified in the 'create_route_type' command does not exist in the design.

**Hypothesis:** There is an incorrect or missing layer name in the 'create_route_type' command, causing Innovus to report an error.

**Suggested actions:**
1. Verify the layer names used in the 'create_route_type' command against the layers defined in your design.
2. Check for typos or misspellings in the layer names specified in the command.

**Knowledge base references:** none
*(follow-up of F-008)*

---

### F-020: Layer name mismatch in route type creation
**Stage:** cts  
**Severity:** ERROR  
**Evidence:** lines 2312-2323

The error suggests that the layer name specified in the 'create_route_type' command does not exist in the design.

**Hypothesis:** There is a typo or incorrect layer name used in the 'create_route_type' command, leading to the syntax error.

**Suggested actions:**
1. Verify the layer names defined in your design and ensure they match exactly with those specified in the 'create_route_type' commands.
2. Check for typos in the layer names within line 2312-2324.

**Knowledge base references:** none
*(follow-up of F-009)*

---

### F-003: Missing library attributes causing warnings and potential errors
**Stage:** init  
**Severity:** WARN  
**Evidence:** lines 131-182

The Innovus init stage is generating numerous WARN messages due to missing 'fanout_load' and 'max_fanout' attributes in cell definitions, which could lead to further issues if not addressed.

**Hypothesis:** The issue stems from incomplete or outdated library files that do not define the required 'fanout_load' attribute for certain pins of cells like AND2X1.

**Suggested actions:**
1. Verify and update the cell definition file '/package/eda/cells/OSU/v2.7/cadence/lib/ami05/s' to include the missing 'fanout_load' attribute.
2. Check other similar cells for any missing attributes that might cause further warnings or errors.

**Knowledge base references:** none

---

### F-012: Missing max_fanout attribute
**Stage:** init  
**Severity:** WARN  
**Evidence:** lines 134-182

The 'max_fanout' attribute on the output pin of AND2X1 cell is missing from the library, causing a warning.

**Hypothesis:** 'max_fanout' attribute is not defined in the AND2X1 cell's library file.

**Suggested actions:**
1. Check the AND2X1 cell definition in the OSU v2.7 cadence library to ensure 'max_fanout' is properly defined.
2. Verify that all required attributes are correctly specified for each pin in the library.

**Knowledge base references:** none
*(follow-up of F-003)*

---

### F-010: Unplaced terms and instances causing connectivity issues
**Stage:** placement  
**Severity:** WARN  
**Evidence:** lines 486-511

The placement stage is encountering nets with unplaced terms or connections to unplaced instances, leading to warnings.

**Hypothesis:** There are unplaced terms or instances in the design that are preventing proper net placement.

**Suggested actions:**
1. Review the unplaced terms and instances listed in the warnings (lines 507-3770) to ensure they are correctly placed.
2. Check if any recently added or modified modules are causing these connectivity issues.
3. Verify that all required scan chains are specified/traced, as indicated by warning at line 486.

**Knowledge base references:** none
*(follow-up of F-001)*

---

### F-014: No scan chain specified
**Stage:** placement  
**Severity:** WARN  
**Evidence:** lines 484-502

The placement process encountered a warning about an unspecified scan chain, which may affect post-implementation verification.

**Hypothesis:** The issue arises because the scan chain <LIBCELL> is not properly defined or referenced in the design.

**Suggested actions:**
1. Verify that the scan chain <LIBCELL> is correctly defined and included in your design.
2. Check if there are any missing references to <LIBCELL> in the cell library or placement constraints.

**Knowledge base references:** none
*(follow-up of F-004)*

---

### F-001: Signoff Run Stopped Due to Missing Process Node
**Stage:** signoff  
**Severity:** UNKNOWN  
**Evidence:** lines 3824-3824

The signoff run stopped due to an unconfigured process node, which is required for accurate extraction.

**Hypothesis:** The Innovus signoff run halted because the process node was not set using 'setDesignMode -process <process node>' before extraction.

**Suggested actions:**
1. Run 'setDesignMode -process <process node>' prior to extraction
2. Check if any other design parameters are missing and configure them as needed

**Knowledge base references:** none

---

## Investigation Notes

- Total templates: 634
- Templates enriched: 11
- Templates skipped by triage: 623
- LLM calls made: 21
- Wall time: 0.0s
- Note: knowledge base is empty — confidence scoring reduced (§12)
