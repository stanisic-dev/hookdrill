# Monitoring

`make monitoring` adds Grafana (:3000), Prometheus (:9090) and Jaeger (:16686). Settings: [.env.example](../.env.example) and `app/config.py`.

Hookdrill has two objectives (SLO), and Prometheus calculates how fast the allowed failures are being used up:

* **99.9 %** of webhooks are stored; a wrong signature is the sender's mistake and does not count;
* for **99 %** of deliveries the first try starts **within 5 seconds**.

There are 14 alerts. Each has a test (`make alerts`) and a section in the [runbook](runbook.md) that says what to do. Tests with invented numbers were not enough: when we stopped all workers of a running system, a wrong alert fired
and the queue depth stood still ([ADR 18](adr/0018-slo-and-alerts.md)). There is no Alertmanager here, so nobody gets called; you see alerts in Prometheus and as marks in Grafana.

![Grafana after all workers were stopped for 110 seconds](img/grafana.png)

*All workers were stopped for 110 seconds, then started again. 1,047 webhooks were sent, all were delivered, 444 of them started late.*
