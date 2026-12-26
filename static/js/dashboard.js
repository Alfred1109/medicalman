/* The dashboard displays only returned data. Missing values remain missing. */
(() => {
    const chartIds = {
        outpatientTrend: 'outpatient-trend-chart',
        revenueComposition: 'revenue-composition-chart',
        departmentWorkload: 'department-workload-chart',
        inpatientDistribution: 'inpatient-distribution-chart'
    };
    const charts = {};
    let activeRequest;

    function setStatus(message, error = false) {
        const node = document.getElementById('dashboard-status');
        node.textContent = message || '';
        node.className = error ? 'alert alert-warning mb-3' : 'text-muted mb-3';
    }

    function renderTable(id, headings, rows) {
        const container = document.getElementById(id + '-table');
        container.replaceChildren();
        if (!rows.length) {
            container.textContent = '当前时间范围内暂无记录。';
            return;
        }
        const table = document.createElement('table');
        table.className = 'table table-sm';
        const head = table.createTHead().insertRow();
        headings.forEach(text => {
            const th = document.createElement('th');
            th.scope = 'col';
            th.textContent = text;
            head.appendChild(th);
        });
        const body = table.createTBody();
        rows.forEach(values => {
            const row = body.insertRow();
            values.forEach(value => {
                const cell = row.insertCell();
                cell.textContent = value == null ? '暂无记录' : String(value);
            });
        });
        container.appendChild(table);
    }

    function chart(id, option, hasData) {
        const node = document.getElementById(id);
        if (!window.echarts) {
            node.textContent = '图表组件未加载，可查看下方数据表。';
            return;
        }
        if (!charts[id]) charts[id] = window.echarts.init(node);
        charts[id].clear();
        if (!hasData) {
            charts[id].setOption({title: {text: '当前时间范围内暂无记录', left: 'center', top: 'middle',
                textStyle: {fontSize: 14, fontWeight: 'normal', color: '#666'}}});
            return;
        }
        option.tooltip.renderMode = 'richText';
        if (option.xAxis) {
            option.grid = {left:10, right:25, top:55, bottom:30, containLabel:true};
            for (const axis of [option.xAxis, option.yAxis]) {
                axis.axisLabel = {hideOverlap:true, width:82, overflow:'truncate'};
                if (axis.type === 'value') axis.splitNumber = node.clientWidth < 400 ? 2 : 4;
            }
            if (option.xAxis.name) Object.assign(option.xAxis, {nameLocation:'middle',nameGap:26});
        }
        charts[id].setOption(option, true);
    }

    function updateCharts(data) {
        const trend = data.outpatientTrend;
        const periods = trend.xAxis.data;
        const values = trend.series[0].data;
        renderTable(chartIds.outpatientTrend, ['日期', '门诊量（人次）'], periods.map((date, i) => [date, values[i]]));
        chart(chartIds.outpatientTrend, {
            tooltip: {trigger: 'axis'}, xAxis: {type: 'category', data: periods},
            yAxis: {type: 'value', minInterval: 1, name: '人次'},
            series: [{name: '门诊量', type: 'line', data: values, connectNulls: false}]
        }, values.some(value => value != null));

        const revenue = data.revenueComposition.data;
        renderTable(chartIds.revenueComposition, ['收入类别', '金额（元）'], revenue.map(row => [row.name, row.value]));
        chart(chartIds.revenueComposition, {tooltip: {trigger: 'axis'},
            grid: {left: '25%', right: '8%', bottom: '10%', top: '10%'},
            xAxis: {type: 'value', name: '元'},
            yAxis: {type: 'category', data: revenue.map(row => row.name)},
            series: [{name: '收入', type: 'bar', data: revenue.map(row => row.value)}]}, revenue.length > 0);

        const work = data.departmentWorkload;
        const names = work.yAxis.data;
        renderTable(chartIds.departmentWorkload, ['科室', ...work.series.map(series => series.name)],
            names.map((name, i) => [name, ...work.series.map(series => series.data[i])]));
        chart(chartIds.departmentWorkload, {tooltip: {trigger: 'axis'}, legend: {},
            grid: {left: '20%', right: '8%', bottom: '8%', top: '15%'},
            xAxis: {type: 'value', minInterval: 1}, yAxis: {type: 'category', data: names},
            series: work.series}, names.length > 0);

        const diagnosis = data.inpatientDistribution.data;
        renderTable(chartIds.inpatientDistribution, ['诊断组', '入院量（人次）'], diagnosis.map(row => [row.name, row.value]));
        chart(chartIds.inpatientDistribution, {tooltip: {trigger: 'item'},
            series: [{name: '入院诊断', type: 'pie', radius: ['40%', '70%'], data: diagnosis}]}, diagnosis.length > 0);
    }

    function updateMetrics(stats) {
        const elements = {outpatient: 'outpatient-count', inpatient: 'inpatient-count',
            revenue: 'revenue-amount', bedUsage: 'bed-usage', averageLos: 'average-los'};
        Object.entries(elements).forEach(([key, id]) => {
            document.getElementById(id).textContent = stats[key]?.value ?? '暂无数据';
        });
    }

    function updateAlerts(alerts) {
        const body = document.getElementById('alerts-table-body');
        body.replaceChildren();
        if (!alerts || !alerts.length) {
            const row = body.insertRow();
            const cell = row.insertCell();
            cell.colSpan = 5;
            cell.className = 'text-center';
            cell.textContent = alerts ? '暂无警报记录' : '警报数据暂未获取';
            return;
        }
        alerts.forEach(alert => {
            const row = body.insertRow();
            [alert.time, alert.type, alert.description, alert.status].forEach(value => {
                row.insertCell().textContent = value == null ? '—' : String(value);
            });
            const cell = row.insertCell();
            cell.textContent = '—';
        });
    }

    function clearDashboard() {
        updateMetrics({});
        updateAlerts(null);
        Object.values(chartIds).forEach(id => {
            renderTable(id, [], []);
            chart(id, {}, false);
        });
    }

    function selectedRange() {
        const range = document.getElementById('date-range').value;
        const params = {date_range: range};
        if (range === 'custom') {
            params.start_date = document.getElementById('start-date').value;
            params.end_date = document.getElementById('end-date').value;
            if (!params.start_date || !params.end_date || params.start_date > params.end_date) {
                throw new Error('请选择有效的开始和结束日期。');
            }
        }
        return params;
    }

    async function loadData() {
        let params;
        try { params = selectedRange(); } catch (error) {
            activeRequest?.abort();
            clearDashboard();
            setStatus(error.message, true);
            return;
        }
        activeRequest?.abort();
        const controller = new AbortController();
        activeRequest = controller;
        document.getElementById('dashboard-loading').style.display = 'block';
        setStatus('正在加载数据');
        try {
            const token = document.querySelector('meta[name="csrf-token"]')?.content || '';
            const response = await fetch('/api/dashboard/metrics', {method: 'POST',
                headers: {'Content-Type': 'application/json', 'X-CSRFToken': token},
                credentials: 'same-origin', body: JSON.stringify(params), signal: controller.signal});
            const result = await response.json();
            if (!response.ok || !result.success) throw new Error(result.error || '数据暂时无法获取。');
            updateMetrics(result.data.stats);
            updateCharts(result.data.charts);
            updateAlerts(result.data.alerts);
            const range = result.date_range;
            const warnings = result.data.warnings || [];
            setStatus(`统计范围 ${range.start} 至 ${range.end}。门诊量按门诊、普通门诊和专家门诊统计，分类口径待医院确认。${warnings.length ? ' ' + warnings.map(note => note.replace(/[。]+$/, '')).join('；') + '。' : ''}`, warnings.length > 0);
        } catch (error) {
            if (error.name === 'AbortError') return;
            clearDashboard();
            setStatus(error.message || '数据加载失败，请重试。', true);
        } finally {
            if (activeRequest === controller) {
                activeRequest = null;
                document.getElementById('dashboard-loading').style.display = 'none';
            }
        }
    }

    function exportDashboard(format) {
        try {
            const params = new URLSearchParams(selectedRange());
            params.set('format', format);
            window.location.assign('/api/dashboard/export_report?' + params);
        } catch (error) {
            setStatus(error.message, true);
        }
    }

    document.addEventListener('DOMContentLoaded', () => {
        const select = document.getElementById('date-range');
        select.addEventListener('change', () => {
            document.getElementById('custom-date-range').style.display = select.value === 'custom' ? 'block' : 'none';
            if (select.value === 'custom') {
                activeRequest?.abort();
                clearDashboard();
                setStatus('请选择开始和结束日期。');
            } else loadData();
        });
        ['start-date', 'end-date'].forEach(id => document.getElementById(id).addEventListener('change', () => {
            if (document.getElementById('start-date').value && document.getElementById('end-date').value) loadData();
        }));
        document.getElementById('refresh-dashboard').addEventListener('click', loadData);
        document.getElementById('export-dashboard').addEventListener('click', () => exportDashboard('pdf'));
        document.getElementById('export-dashboard-html').addEventListener('click', () => exportDashboard('html'));
        window.addEventListener('resize', () => Object.values(charts).forEach(chart => chart.resize()));
        loadData();
    });
})();
