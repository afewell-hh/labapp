# Grafana dashboard prototypes

These JSON dashboards are independent review artifacts. The release manifest does not reference them, so the appliance does not install them. Import them only into a disposable Grafana instance while evaluating [dashboard research #607](https://github.com/afewell-hh/labapp/issues/607).

- `fabric-triage.json` asks which **reporting** switch, BGP neighbor, or interface needs inspection. It is topology independent. It has no expected-switch inventory; missing telemetry cannot be counted as healthy. Use one fabric per Prometheus datasource until an explicit fabric identity label exists.
- `vaidc-attachment-observation.json` uses the four server-facing ports from the R1 `course-wiring.yaml` for server-01 and server-05. It selects the observed `labapp_release="r1"` label and is tied to Fabric 0.96.4. Check the live `Connection` objects and metric labels before use in a course.

Both dashboards select a Grafana `Prometheus` datasource. R1's live Fabric series have no `env` label, so neither prototype depends on one. Stat panels disable value coloring so Grafana’s default thresholds cannot imply health. The node and interface selectors carry context into links to the shipped BGP, interface and log dashboards; the generic overview itself remains fleet-wide. The VAIDC view includes physical port and BGP state histories for comparison around a student action, while noting that an attachment need not change either state.

The six raw-state panels map numeric interface and BGP values to the names in [Fabric v0.96.4's Agent API](https://github.com/githedgehog/fabric/blob/v0.96.4/api/agent/v1beta1/agent_types.go). The generic admin-up/non-operational table shows the operational value and can include unused virtual ports; compare rows with expected wiring. Its top-ten throughput panels select ten series at each sample, so more than ten distinct interfaces may appear across a time range.

The dashboards have no utilization thresholds or error/discard rates: saved R1 evidence establishes metric presence for inbound utilization and BGP state, but not the value ranges or reset behavior needed to set correct thresholds and rates. A dashboard cannot establish VPC attachment acceptance or forwarding; use the Fabric API and a traffic test for those checks. The VAIDC view labels the four expected port pairs and does not create synthetic traffic or change the VM.

For a disposable test: import a JSON file in Grafana, select the Prometheus datasource, confirm each query's labels and units against actual samples, then compare the panels with `kubectl` and a bounded traffic test. Keep the six shipped course dashboard UIDs untouched until a separate course and image release review.
