"""Seed the graph with DEMO DATA.

IMPORTANT: Every node below is FICTIONAL demo data for the hackathon demo.
Dealership name "Velocity Motors", all customers, vehicles, tickets and
policies are invented for demonstration. The UI labels this clearly.
Run:  python -m app.seed

Velocity Motors is a fictional US dealership (Eastern time): prices are
USD, mileage is in miles, and seeded deadlines are sane business times in
America/New_York. This mirrors MemoryGraph._seed in app/memory_graph.py.
"""
from app.graph import get_graph, ensure_schema, wipe_graph

DEMO = True  # marker: this file only ever writes fictional demo data


def seed():
    graph, mode = get_graph(auto_seed=False)
    print(f"FalkorDB mode: {mode}")
    if mode == "memory":
        # MemoryGraph has no Cypher engine — reset natively via its own seeder
        # (which mirrors this file's FICTIONAL dataset, incl. service fields).
        graph._nodes.clear()
        graph._rels.clear()
        graph._next_id = 1
        graph._seed()
        # Persist the fresh seed as a NEW generation so every other
        # instance adopts it (and clears its demo timezone override) —
        # an explicit Reset is the ONLY path that clears demo captures,
        # and a stale instance can never resurrect pre-reset data.
        from app.graph import persist_demo_graph
        persist_demo_graph(new_generation=True)
        print("Seeded (FICTIONAL demo data, memory mode):")
        for label, c in sorted(graph.stats().items()):
            print(f"  {label}: {c}")
        return
    wipe_graph(graph)
    ensure_schema(graph)

    from app import timeutil
    ET = timeutil.tz_for("America/New_York")
    biz = lambda d, h, m=0: timeutil.biz_ms(ET, d, h, m)  # noqa: E731

    # --- Staff ---
    graph.query("""
        CREATE (:Staff {name:'Sarah Mitchell', role:'sales_manager'}),
               (:Staff {name:'Jake Turner', role:'sales_agent'}),
               (:Staff {name:'Ryan Brooks', role:'service_advisor'}),
               (:Staff {name:'Mike Torres', role:'used_car_manager'}),
               (:Staff {name:'Dana Cole', role:'internet_manager'}),
               (:WorkspaceSettings {id:'settings',
                                    manager_name:'Sarah Mitchell',
                                    backup_approver:'Mike Torres',
                                    after_hours_rule:'morning_owner',
                                    after_hours_start:20,
                                    morning_owner:'Dana Cole',
                                    service_rings_from:'07:30',
                                    list_ready_by:'08:30',
                                    doors_open:'09:00',
                                    sweep_time:'10:00'})
    """)

    # --- Policies (Company Brain knowledge) ---
    graph.query("""
        CREATE (:Policy {topic:'warranty', content:'All vehicles include a 3-year / 36,000-mile powertrain warranty. Extended warranty available up to 5 years.'}),
               (:Policy {topic:'return', content:'7-day exchange policy on certified pre-owned vehicles, no questions asked.'}),
               (:Policy {topic:'financing', content:'In-house financing available: 20% down payment, up to 72-month terms, approval within 2 hours.'}),
               (:Policy {topic:'test_drive', content:'Test drives are free and take 30 minutes. Bring your driver license.'})
    """)

    # --- Vehicles (fictional inventory, USD / miles / title status) ---
    graph.query("""
        CREATE (:Vehicle {stock_no:'VM-101', make:'Toyota', model:'RAV4', year:2021, price:26500, status:'available', colour:'black', body_type:'suv', mileage:58200, title_status:'clean'}),
               (:Vehicle {stock_no:'VM-102', make:'Honda', model:'Civic', year:2022, price:21900, status:'available', colour:'red', body_type:'sedan', mileage:34100, title_status:'clean'}),
               (:Vehicle {stock_no:'VM-103', make:'Kia', model:'Sportage', year:2021, price:24900, status:'available', colour:'black', body_type:'suv', mileage:62400, title_status:'clean'}),
               (:Vehicle {stock_no:'VM-104', make:'Hyundai', model:'Tucson', year:2020, price:22700, status:'available', colour:'white', body_type:'suv', mileage:71900, title_status:'clean'}),
               (:Vehicle {stock_no:'VM-105', make:'Ford', model:'F-150', year:2022, price:41900, status:'available', colour:'silver', body_type:'pickup', mileage:48300, title_status:'clean'}),
               (:Vehicle {stock_no:'VM-106', make:'Honda', model:'Accord', year:2019, price:18900, status:'sold', colour:'grey', body_type:'sedan', mileage:88400, title_status:'clean'}),
               (:Vehicle {stock_no:'VM-107', make:'Honda', model:'CR-V', year:2022, price:29800, status:'available', colour:'blue', body_type:'suv', mileage:41300, title_status:'clean'}),
               (:Vehicle {stock_no:'VM-108', make:'Toyota', model:'Corolla', year:2023, price:20500, status:'available', colour:'white', body_type:'sedan', mileage:21900, title_status:'clean'}),
               (:Vehicle {stock_no:'VM-109', make:'Jeep', model:'Wrangler', year:2020, price:27900, status:'available', colour:'green', body_type:'suv', mileage:95600, title_status:'rebuilt'}),
               (:Vehicle {stock_no:'VM-110', make:'Nissan', model:'Rogue', year:2023, price:31500, status:'available', colour:'silver', body_type:'suv', mileage:28700, title_status:'clean'})
    """)

    # --- Customers (fictional) ---
    graph.query("""
        CREATE (:Customer {name:'John Miller', phone:'+16145550111', budget:30000, segment:'mid'}),
               (:Customer {name:'Sarah Johnson', phone:'+12125550143', budget:45000, segment:'premium'}),
               (:Customer {name:'Mike Davis', phone:'+13125550176', budget:22000, segment:'budget'}),
               (:Customer {name:'Emily Carter', phone:'+14155550198', budget:65000, segment:'premium'}),
               (:Customer {name:'David Thompson', phone:'+12145550120', budget:28000, segment:'mid'})
    """)

    # --- Relationships: interests, ownership, history ---
    graph.query("""
        MATCH (c:Customer {phone:'+16145550111'}), (v:Vehicle {stock_no:'VM-101'})
        CREATE (c)-[:INTERESTED_IN]->(v)
        """)
    graph.query("""
        MATCH (c:Customer {phone:'+12125550143'}), (v1:Vehicle {stock_no:'VM-103'}), (v2:Vehicle {stock_no:'VM-107'})
        CREATE (c)-[:VIEWED]->(v1), (c)-[:VIEWED]->(v2)
        """)
    graph.query("""
        MATCH (c:Customer {phone:'+14155550198'}), (v:Vehicle {stock_no:'VM-106'})
        CREATE (c)-[:OWNS]->(v)
        """)

    # --- Past conversations (memory across sessions) ---
    graph.query("""
        MATCH (c:Customer {phone:'+16145550111'})
        CREATE (conv:Conversation {timestamp: $ts, summary:'Asked about RAV4 financing options', intent:'sales'})
        CREATE (c)-[:HAD]->(conv)
        """, params={"ts": biz(-3, 10, 15)})
    graph.query("""
        MATCH (c:Customer {phone:'+14155550198'})
        CREATE (conv:Conversation {timestamp: $ts, summary:'Complained about delayed service appointment', intent:'service'})
        CREATE (c)-[:HAD]->(conv)
        """, params={"ts": biz(-2, 15, 45)})

    # --- Tickets (one high-priority open -> churn-risk demo) ---
    graph.query("""
        MATCH (c:Customer {phone:'+14155550198'})
        CREATE (t:Ticket {id:'T-9001', issue:'Service appointment delayed twice', status:'open', priority:'high', stage:'diagnosing', created: $ts})
        CREATE (c)-[:REPORTED]->(t)
        """, params={"ts": biz(-2, 16, 0)})
    graph.query("""
        MATCH (c:Customer {phone:'+13125550176'})
        CREATE (t:Ticket {id:'T-9002', issue:'Scratch on delivered Corolla bumper', status:'open', priority:'normal', stage:'received', created: $ts})
        CREATE (c)-[:REPORTED]->(t)
        """, params={"ts": biz(-1, 11, 30)})

    # --- Callback promises (FICTIONAL): "nobody returns my calls" ---
    import time as _t
    _now = int(_t.time() * 1000)
    now_et = timeutil.now_in(ET)
    cb2_due = biz(0, 16, 30) if now_et.hour < 16 else biz(1, 10, 0)
    graph.query("""
        CREATE (:Callback {id:'CB-1', customer_phone:'+16145550111', customer_name:'John Miller',
                           staff:'Ryan Brooks', topic:'Service appointment confirmation',
                           promised_at: $p1, created_at: $c1, status:'pending'}),
               (:Callback {id:'CB-2', customer_phone:'+12125550143', customer_name:'Sarah Johnson',
                           staff:'Jake Turner', topic:'Test drive follow-up (Sportage)',
                           promised_at: $p2, created_at: $c2, status:'pending'}),
               (:Callback {id:'CB-3', customer_phone:'+13125550176', customer_name:'Mike Davis',
                           staff:'Ryan Brooks', topic:'Warranty claim update',
                           promised_at: $p3, created_at: $c3, status:'done',
                           done_at: $d3, done_on_time: true}),
               (:Callback {id:'CB-4', customer_phone:'+12145550120', customer_name:'David Thompson',
                           staff:'Jake Turner', topic:'Financing options walkthrough',
                           promised_at: $p4, created_at: $p4 - 10800000, status:'done',
                           done_at: $d4, done_on_time: true}),
               (:Callback {id:'CB-5', customer_phone:'+12125550143', customer_name:'Sarah Johnson',
                           staff:'Ryan Brooks', topic:'Sportage price quote',
                           promised_at: $p5, created_at: $p5 - 10800000, status:'done',
                           done_at: $d5, done_on_time: true}),
               (:Callback {id:'CB-6', customer_phone:'+16145550111', customer_name:'John Miller',
                           staff:'Jake Turner', topic:'Trade-in valuation follow-up',
                           promised_at: $p6, created_at: $p6 - 10800000, status:'done',
                           done_at: $d6, done_on_time: true}),
               (:Callback {id:'CB-7', customer_phone:'+14155550198', customer_name:'Emily Carter',
                           staff:'Ryan Brooks', topic:'Delivery day confirmation',
                           promised_at: $p7, created_at: $p7 - 10800000, status:'done',
                           done_at: $d7, done_on_time: true}),
               (:Callback {id:'CB-8', customer_phone:'+13125550176', customer_name:'Mike Davis',
                           staff:'Jake Turner', topic:'Bumper repair estimate',
                           promised_at: $p8, created_at: $p8 - 10800000, status:'done',
                           done_at: $d8, done_on_time: true}),
               (:Callback {id:'CB-9', customer_phone:'+12145550120', customer_name:'David Thompson',
                           staff:'Ryan Brooks', topic:'Warranty paperwork check',
                           promised_at: $p9, created_at: $p9 - 10800000, status:'done',
                           done_at: $d9, done_on_time: true}),
               (:Callback {id:'CB-10', customer_phone:'+12125550143', customer_name:'Sarah Johnson',
                           staff:'Jake Turner', topic:'Lease-end options',
                           promised_at: $p10, created_at: $p10 - 10800000, status:'done',
                           done_at: $d10, done_on_time: false}),
               (:Callback {id:'CB-11', customer_phone:'+16145550111', customer_name:'John Miller',
                           staff:'Ryan Brooks', topic:'Service loaner arrangement',
                           promised_at: $p11, created_at: $p11 - 10800000, status:'done',
                           done_at: $d11, done_on_time: true})
        """, params={"p1": biz(-1, 16, 0), "c1": biz(-1, 9, 30),
                     "p2": cb2_due, "c2": _now - 3600 * 1000,
                     "p3": biz(-2, 14, 0), "c3": biz(-3, 10, 0), "d3": biz(-2, 13, 40),
                     "p4": biz(-4, 11, 0), "d4": biz(-4, 10, 35),
                     "p5": biz(-5, 15, 0), "d5": biz(-5, 14, 20),
                     "p6": biz(-6, 12, 30), "d6": biz(-6, 12, 5),
                     "p7": biz(-8, 10, 0), "d7": biz(-8, 9, 45),
                     "p8": biz(-9, 16, 0), "d8": biz(-9, 15, 30),
                     "p9": biz(-11, 13, 0), "d9": biz(-11, 12, 40),
                     "p10": biz(-12, 14, 0), "d10": biz(-12, 15, 10),
                     "p11": biz(-13, 11, 30), "d11": biz(-13, 11, 0)})

    # --- Staff promises (FICTIONAL): one deliberately overdue example
    # (Emily's spare key, due yesterday); kept promises balance it ---
    graph.query("""
        CREATE (:Promise {id:'PR-1', customer_phone:'+14155550198', customer_name:'Emily Carter',
                          staff:'Jake Turner', promise:'Ship the spare key to Emily Carter',
                          deadline_at: $d1, created_at: $c1, status:'pending',
                          source:'staff', callback_id:''}),
               (:Promise {id:'PR-2', customer_phone:'+13125550176', customer_name:'Mike Davis',
                          staff:'Ryan Brooks', promise:'Bumper scratch repair completed by Friday',
                          deadline_at: $d2, created_at: $c2, status:'pending',
                          source:'staff', callback_id:''}),
               (:Promise {id:'PR-3', customer_phone:'+12125550143', customer_name:'Sarah Johnson',
                          staff:'Jake Turner', promise:'Send the Sportage window sticker and price breakdown',
                          deadline_at: $d3, created_at: $c3, status:'done', done_at: $k3,
                          source:'staff', callback_id:''}),
               (:Promise {id:'PR-4', customer_phone:'+16145550111', customer_name:'John Miller',
                          staff:'Ryan Brooks', promise:'Confirm the RAV4 service loaner for Monday',
                          deadline_at: $d4, created_at: $c4, status:'done', done_at: $k4,
                          source:'staff', callback_id:''}),
               (:Promise {id:'PR-5', customer_phone:'+12145550120', customer_name:'David Thompson',
                          staff:'Jake Turner', promise:'Call David Thompson with the trade-in number',
                          deadline_at: $d5, created_at: $c5, status:'pending',
                          source:'staff', callback_id:''})
        """, params={"d1": biz(-1, 17, 0), "c1": biz(-3, 10, 0),
                     "d2": biz(2, 17, 0), "c2": biz(-1, 11, 0),
                     "d3": biz(-4, 12, 0), "c3": biz(-5, 9, 0), "k3": biz(-4, 11, 15),
                     "d4": biz(-6, 15, 0), "c4": biz(-7, 10, 30), "k4": biz(-6, 14, 5),
                     "d5": biz(0, 9, 30), "c5": biz(-1, 16, 45)})

    # --- Service history (FICTIONAL): days since last service per vehicle ---
    _D = 24 * 3600 * 1000
    _svc = {"VM-101": 165, "VM-102": 40, "VM-103": 90, "VM-104": 20,
            "VM-105": 60, "VM-106": 210, "VM-107": 120, "VM-108": 10,
            "VM-109": 75, "VM-110": 30}
    graph.query("""
        UNWIND keys($svc) AS sn
        MATCH (v:Vehicle {stock_no: sn})
        SET v.last_service_date = $now - $svc[sn] * $day,
            v.service_interval_miles = 5000
        """, params={"svc": _svc, "now": _now, "day": _D})

    # --- verify ---
    res = graph.query("MATCH (n) RETURN labels(n)[0] AS label, count(n) AS c ORDER BY label")
    print("Seeded (FICTIONAL demo data):")
    for row in res.result_set:
        print(f"  {row[0]}: {row[1]}")


def seed_workspace(graph, mode, dealer_name, owner_name):
    """Starter kit for a NEW SaaS workspace: the owner as staff + the standard
    policy pack. Deliberately NO customers and NO vehicles — a real dealership
    adds its own data. (The fictional dataset lives only in seed(), demo-only.)
    """
    policies = [
        ("warranty", "All vehicles include a 3-year / 36,000-mile powertrain warranty. Extended warranty available up to 5 years."),
        ("return", "7-day exchange policy on certified pre-owned vehicles, no questions asked."),
        ("financing", "In-house financing available: 20% down payment, up to 72-month terms, approval within 2 hours."),
        ("test_drive", "Test drives are free and take 30 minutes. Bring your driver license."),
    ]
    if mode == "memory":
        graph._add_node("Staff", {"name": owner_name or "Owner", "role": "owner"})
        graph._add_node("WorkspaceSettings",
                        {"id": "settings",
                         "manager_name": owner_name or "Owner",
                         "backup_approver": "",
                         "after_hours_rule": "morning_owner",
                         "after_hours_start": 20})
        for topic, content in policies:
            graph._add_node("Policy", {"topic": topic, "content": content})
        return

    def esc(s):
        return (s or "").replace("'", "\\'")

    graph.query(f"CREATE (:Staff {{name:'{esc(owner_name or 'Owner')}', role:'owner'}}),"
                f"(:WorkspaceSettings {{id:'settings',"
                f"manager_name:'{esc(owner_name or 'Owner')}',"
                f"backup_approver:'',after_hours_rule:'morning_owner',"
                f"after_hours_start:20}})")
    creates = ",\n".join(
        f"(:Policy {{topic:'{t}', content:'{esc(c)}'}})" for t, c in policies)
    graph.query(f"CREATE {creates}")


if __name__ == "__main__":
    seed()
