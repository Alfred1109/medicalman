/** 财务分析页面，图表只展示接口返回的数据。 */
(function () {
    const formatDate = date => [date.getFullYear(), String(date.getMonth() + 1).padStart(2, '0'), String(date.getDate()).padStart(2, '0')].join('-');
    const status = () => document.getElementById('finance-status');
    const money = value => value == null ? '—' : `¥${Number(value).toLocaleString('zh-CN', {minimumFractionDigits: 2, maximumFractionDigits: 2})}`;
    let charts = {};
    let requestId = 0;

    function showTable(name, rows) {
        const details = document.getElementById(`finance-${name}-details`);
        if (!details) return;
        details.hidden = rows.length === 0;
        if (!rows.length) return;
        const body = details.querySelector('tbody');
        body.replaceChildren();
        for (const [label, ...amounts] of rows) {
            const row = body.insertRow();
            const head = document.createElement('th');
            head.scope = 'row';
            head.textContent = label || '未标注';
            row.append(head);
            for (const amount of amounts) {
                row.insertCell().textContent = amount == null ? '缺失' : money(amount);
            }
        }
    }

    function clearView() {
        ['totalRevenue', 'totalExpense', 'balance', 'balanceRate'].forEach(id => { document.getElementById(`metric-${id}`).textContent = '—'; });
        Object.values(charts).forEach(chart => chart.clear());
        for (const name of ['trend', 'composition', 'department']) showTable(name, []);
    }

    function showChart(name, option) {
        const chart = charts[name];
        if (!chart) return;
        if (!option.series.some(series => series.data.some(item => item != null))) {
            chart.setOption({title: {text:'所选期间暂无可用数据', top:'middle', left:'center',
                textStyle:{fontSize:14, fontWeight:'normal', color:'#526174'}}}, true);
            return;
        }
        option.tooltip.renderMode = 'richText';
        if (window.matchMedia('(prefers-reduced-motion: reduce)').matches) option.animation = false;
        if (name === 'composition' && option.series[0].type === 'pie') {
            Object.assign(option.series[0], {center:['50%', '59%'], radius:['32%','58%'],
                label:{show:false}, labelLine:{show:false}});
            option.legend = {type:'scroll', top:5};
        } else {
            option.grid = {containLabel:true, left:8, right:24, top:62, bottom:26};
            for (const axis of [option.xAxis, option.yAxis]) {
                axis.axisLabel = {hideOverlap:true, width:72, overflow:'truncate'};
                if (axis.type === 'value') {
                    axis.splitNumber = chart.getWidth() < 400 ? 2 : 4;
                    axis.name = name === 'trend' ? '元' : '';
                }
            }
            if (name === 'department') option.series.forEach(series => { series.name += '（元）'; });
            option.legend.data = option.series.map(series => series.name);
        }
        chart.setOption(option, true);
    }

    async function load() {
        const start = document.getElementById('finance-start').value;
        const end = document.getElementById('finance-end').value;
        const thisRequest = ++requestId;
        clearView();
        if (!start || !end || start > end) { status().textContent = '请选择有效的开始和结束日期。'; return; }
        const quality = document.getElementById('finance-quality');
        if (quality?.href) {
            const link = new URL(quality.href);
            link.searchParams.set('start_date', start);
            link.searchParams.set('end_date', end);
            quality.href = link.href;
        }
        status().textContent = '正在读取财务数据…';
        try {
            const response = await fetch(`/analytics/api/financial/analysis?${new URLSearchParams({start_date: start, end_date: end})}`, {credentials: 'same-origin'});
            const payload = await response.json();
            if (thisRequest !== requestId) return;
            if (!response.ok || !payload.success) throw new Error(payload.error || '读取财务数据失败');
            const {summary = [], composition = {}, department = {}, totals = {}, warnings = [], periods = null} = payload.data || {};
            document.getElementById('metric-totalRevenue').textContent = money(totals.income);
            document.getElementById('metric-totalExpense').textContent = money(totals.expense);
            document.getElementById('metric-balance').textContent = money(totals.balance);
            document.getElementById('metric-balanceRate').textContent = totals.balance_rate == null ? '—' : `${Number(totals.balance_rate).toFixed(2)}%`;
            const monthly = {};
            summary.forEach(row => {
                if (!row.date || !['income', 'expense'].includes(row.type) || !Number.isFinite(row.amount)) return;
                const month = row.date.slice(0, 7);
                monthly[month] ||= {income: null, expense: null};
                monthly[month][row.type] = (monthly[month][row.type] ?? 0) + row.amount;
            });
            const first = Number(start.slice(0, 4)) * 12 + Number(start.slice(5, 7)) - 1;
            const last = Number(end.slice(0, 4)) * 12 + Number(end.slice(5, 7)) - 1;
            const months = Array.isArray(periods) ? periods : last - first < 2000 ? Array.from({length: last - first + 1}, (_, offset) => {
                const n = first + offset;
                return `${String(Math.floor(n / 12)).padStart(4, '0')}-${String(n % 12 + 1).padStart(2, '0')}`;
            }) : [];
            showTable('trend', months.map(month => [month, monthly[month]?.income, monthly[month]?.expense]));
            showChart('trend', {tooltip: {trigger: 'axis'}, legend: {data: ['收入', '支出']},
                xAxis: {type: 'category', data: months}, yAxis: {type: 'value', name: '元'},
                series: ['income', 'expense'].map((key, i) => ({
                    name: ['收入', '支出'][i], type: 'line', connectNulls: false, showAllSymbol: true,
                    symbolSize: 8, data: months.map(month => monthly[month]?.[key] ?? null)
                }))});
            const compositionItems = Object.entries(composition);
            showTable('composition', compositionItems);
            showTable('department', (department.departments || []).map((name, i) =>
                [name, department.income?.[i], department.expense?.[i]]));
            if (compositionItems.some(([, value]) => value < 0) ||
                (compositionItems.length && compositionItems.every(([, value]) => value === 0))) {
                showChart('composition', {tooltip: {trigger: 'axis'}, legend: {data: ['收入分类']}, xAxis: {type:'value', name:'元'}, yAxis: {type:'category', data:compositionItems.map(([name]) => name)}, series:[{name:'收入分类', type:'bar', data:compositionItems.map(([, value]) => value)}]});
            } else {
                showChart('composition', {tooltip: {trigger: 'item'}, legend: {top: 30}, series: [{name: '收入分类', type: 'pie', radius: ['40%', '70%'], data: compositionItems.map(([name, value]) => ({name, value}))}]});
            }
            showChart('department', {tooltip: {trigger: 'axis'}, legend: {data: ['收入', '支出']}, grid: {left: 90, right: 20}, xAxis: {type: 'value', name: '元'}, yAxis: {type: 'category', data: department.departments || []}, series: [{name: '收入', type: 'bar', data: department.income || []}, {name: '支出', type: 'bar', data: department.expense || []}]});
            const notes = [];
            if (!summary.length) notes.push('所选期间未查到可归属的财务汇总记录');
            if (!months.length) notes.push('所选期间过长，收支趋势图暂不显示');
            if (!Object.keys(composition).length) notes.push('没有收入分类数据');
            if (!department.departments?.length) notes.push('没有科室财务数据');
            notes.push(...(department.warnings || []));
            notes.push(...warnings);
            notes.push('收支差额为财务汇总表的收入减支出，不等同于会计利润');
            if (!Object.keys(charts).length) notes.push('图表组件未加载');
            status().textContent = notes.map(note => note.replace(/[。]+$/, '')).join('。') + '。';
        } catch (error) {
            if (thisRequest !== requestId) return;
            clearView();
            status().textContent = `财务数据读取失败：${error.message}。请核对数据源后重试。`;
        }
    }

    document.addEventListener('DOMContentLoaded', () => {
        const end = new Date();
        const start = new Date(end.getFullYear(), end.getMonth(), end.getDate() - 29);
        document.getElementById('finance-start').value = formatDate(start);
        document.getElementById('finance-end').value = formatDate(end);
        if (window.echarts) {
            charts = {trend: echarts.init(document.getElementById('revenue-trend-chart')), composition: echarts.init(document.getElementById('revenue-composition-chart')), department: echarts.init(document.getElementById('department-finance-chart'))};
            const resize = () => Object.values(charts).forEach(chart => chart.resize());
            window.addEventListener('resize', resize);
            document.addEventListener('fullscreenchange', resize);
            document.addEventListener('keydown', async event => {
                if (event.key !== 'Escape' || !document.fullscreenElement?.matches('.analysis-chart')) return;
                try {
                    await document.exitFullscreen();
                } catch (_) {
                    if (document.fullscreenElement) status().textContent = '请再点击全屏按钮退出。';
                }
            });
            for (const chart of Object.values(charts)) {
                const panel = chart.getDom().closest('.analysis-chart');
                const title = panel.querySelector('.chart-title').textContent;
                for (const button of panel.querySelectorAll('.chart-action')) {
                    button.setAttribute('aria-label', button.title + title);
                    button.addEventListener('click', async () => {
                        if (button.dataset.action === 'download') {
                            const link = document.createElement('a');
                            link.download = title + '.png';
                            link.href = chart.getDataURL({pixelRatio:2, backgroundColor:'#fff'});
                            link.click();
                        } else {
                            try {
                                if (document.fullscreenElement) await document.exitFullscreen();
                                else await panel.requestFullscreen();
                            } catch (_) { status().textContent = '当前浏览器无法打开全屏图表。'; }
                        }
                    });
                }
            }
        }
        document.getElementById('finance-filter').addEventListener('submit', event => {event.preventDefault(); load();});
        document.getElementById('export-finance').addEventListener('click', async () => {
            const start = document.getElementById('finance-start').value;
            const end = document.getElementById('finance-end').value;
            if (!start || !end || start > end) {status().textContent = '请选择有效的开始和结束日期。'; return;}
            try {
                const response = await fetch(`/analytics/api/financial/export?${new URLSearchParams({start_date: start, end_date: end})}`, {credentials: 'same-origin'});
                if (!response.ok) {const body = await response.json(); throw new Error(body.error || '导出失败');}
                const url = URL.createObjectURL(await response.blob());
                const link = document.createElement('a'); link.href = url; link.download = `财务分析报告_${start}_至_${end}.csv`; link.click();
                setTimeout(() => URL.revokeObjectURL(url), 1000);
                status().textContent = '财务数据已导出为 CSV。';
            } catch (error) {status().textContent = `导出失败：${error.message}`;}
        });
        load();
    });
})();
