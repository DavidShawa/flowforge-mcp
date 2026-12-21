# Product

<!-- impeccable:product-schema 1 -->

## Platform

web

## Stack

Delegated: plain HTML, CSS and JavaScript modules with no build step, served by FastAPI from the same Python package. One command starts it, and it reads the SQLite file that the MCP servers write.

## Users

- The developer, who runs the demo and wants to see what an agent does to the workflow system while it does it. The browser sits next to the MCP client on one desktop screen, so it often has only half the width.
- Prospective freelance clients, who judge the project from a live demo or a recording.

## Product Purpose

An agent builds approval processes from plain language and then runs requests through them. The web view shows that work as it happens: the process being drawn, the request moving through it, who it waits for, and which calls were refused. It succeeds when someone who sees no tool output can still say what just happened.

## Positioning

The workflow system itself is built by the agent. Everything on screen was created, refused or confirmed through MCP tools.

## Operating Context

- Five MCP servers, one per demo user, share one SQLite file. The web view is one more reader of it.
- `docs/demo.md` is the ten-step script that drives the demo.
- Definitions use BPMN names. Published versions never change, and a request finishes on the version it started with.

## Capabilities and Constraints

- The web view is read-only. Publishing and approving stay in the MCP tools, where the confirmation rules are.
- It shows everything in the database, whoever is asking, so it only listens on this machine.
- Phase 1 has no rejection, resubmission or countersigning, so the view must not suggest them.
- The interface is in Chinese and English, and starts in Chinese. Names, form fields and comments are data and are shown as they were written. Amounts are in USD.

## Brand Commitments

- Name: Flowforge. The repository is `flowforge-mcp`.

## Evidence on Hand

- Seed company "Brightwater Instruments" with ten fictional people, in `src/flowforge/seed.py`.
- Two demo definitions in `src/flowforge/examples/`.
- There are no customers, metrics or testimonials. Do not invent any.

## Product Principles

1. Show what the database says, never a guess at it.
2. The newest change is always findable without searching.
3. A refusal is a feature of the product, so it is as visible as a success.
4. Mock data only, and nothing that points to a real company.
