# Log Analysis Report

**File:** tests/fixtures/innovus/basic.log
**Tool:** innovus 21.13-s100_1
**Run date:** 2026-05-16T10:57:45
**Stages detected:** init, floorplan, power_planning, placement, cts, routing, signoff
**Stages completed:** none/unknown
**Stages missing completion:** none/unknown

## Summary

- 0 high-confidence findings
- 0 medium-confidence findings
- 2 tentative findings
- 0 potential issues not investigated (budget exhausted)

## Tentative Findings

### F-001: Cell U1234 overlaps with blockage BLK_A
**Stage:** placement  
**Severity:** ERROR  
**Evidence:** lines 12-22

The placement of cell U1234 violates design constraints by overlapping with blockage area BLK_A.

**Hypothesis:** Cell U1234 was placed in a location that conflicts with the predefined blockage area BLK_A, likely due to an incorrect placement command or constraint violation.

**Suggested actions:**
1. Review the placement commands for cell U1234 to ensure it does not overlap with any blockages.
2. Check the design constraints and ensure they are correctly defined to avoid such overlaps.

**Knowledge base references:** none

---

### F-002: Cell U1234 Overlaps Blockage BLK_A
**Stage:** placement  
**Severity:** ERROR  
**Evidence:** lines 12-22

During placement, cell U1234 overlaps with blockage area BLK_A, violating design constraints.

**Hypothesis:** The placement tool may have attempted to place cell U1234 in a location that was not available due to the presence of other cells or routing.

**Suggested actions:**
1. Review the placement report for any warnings about insufficient space or overlapping cells.
2. Check if there are any recent changes in the design that might have introduced this overlap, such as new blockages or cell placements.

**Knowledge base references:** none
*(follow-up of F-001)*

---

## Investigation Notes

- Total templates: 19
- Templates enriched: 1
- Templates skipped by triage: 18
- LLM calls made: 2
- Wall time: 0.0s
- Note: knowledge base is empty — confidence scoring reduced (§12)
