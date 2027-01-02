"use strict";
let select_diff_buffer = [];

const addToDiffSelection = (node) => {
    select_diff_buffer.push(node.getAttribute('data-run-id'));
    return false;
}

const getCompareChartOptions = (legend, series, chart_type='line', x_axis='time', y_axis_name, mark_area=null,  graphic=null, comparison_details=null, comparison_identifiers=null) => {
    let tooltip_trigger = (chart_type=='line') ? 'axis' : 'item';

    let series_count = series.length;
    let max = 0
    series.forEach(item => {
        if(item == undefined) return;
        max = Math.max(max, ...item)
    })

    // max 5 significant digits if < 1. toFixed(5) would round values below 0.00001 to an axis max of 0 and hide all bars
    max = (Math.abs(max) < 1) ? parseFloat((max*1.2).toPrecision(5)) : Math.ceil(max*1.2)

    let options =  {
        tooltip: {
            triggerOn: 'click',
            enterable: true,
            formatter: function (params, ticket, callback) {
                if(params.componentType != 'series') return; // no overlay for markLine and markArea etc.
                if (select_diff_buffer.length > 0) {
                    window.open(`/compare.html?ids=${select_diff_buffer[0]},${comparison_details[params.seriesIndex][params.dataIndex].run_id}`, '_blank');
                    select_diff_buffer = [] // reset
                    return false;
                }

                const detail = comparison_details[params.seriesIndex][params.dataIndex];
                const run_id = escapeString(detail.run_id);
                const gmt_hash = escapeString(detail.gmt_hash);
                const commit_link = getRepoRefUrl(detail.repo, 'commit');
                const commit_hash = escapeString(detail.commit_hash);
                const commit_hash_link = commit_link
                    ? `<a href="${escapeString(commit_link + detail.commit_hash)}" target="_blank">${commit_hash}</a>`
                    : commit_hash;
                return `<strong>${escapeString(detail.name)}</strong><br>
                        run_id: <a href="/stats.html?id=${run_id}"  target="_blank">${run_id}</a><br>
                        date: ${escapeString(detail.created_at)}<br>
                        value: ${numberFormatter.format(params.value)}<br>
                        commit_timestamp: ${escapeString(detail.commit_timestamp)}<br>
                        commit_hash: ${commit_hash_link}<br>
                        gmt_hash: <a href="https://github.com/green-coding-solutions/green-metrics-tool/commit/${gmt_hash}" target="_blank">${gmt_hash}</a><br>
                        <br>
                        👉 <a href="" class="select-diff-run" onClick="return addToDiffSelection(this);" data-run-id="${run_id}" target="_blank">Diff with ... (?)</a>
                        `;
            },
        },
        xAxis: [],
        yAxis: [],
        areaStyle: {},
        grid: [],
        series: [],
        animation: false,
        graphic: graphic,
        legend: [],
    }

    series.forEach((item, index) => {
        options.xAxis.push(
            {
                    gridIndex: index,
                    type: x_axis,
                    splitLine: {show: false},
                    name: [legend[index]],
                    nameLocation: 'center',
                    axisLabel: {show: false},
                }
        );

        options.yAxis.push(
            {
              gridIndex: index,
              splitLine: {show: true},
              max: max,
              axisLabel: {show: false},
            }
        );
        options.grid.push(
            {
              left: `${10 + (90 / series_count) * index}%`,
              right: `${100 - (10 + (90 / series_count) * (index+1))}%`,
              type: 'value',
              bottom: 30,
              containLabel: false
            }
        );
        options.legend.push(
            {
              data: legend[index],
              bottom: 0,
              show: false,
              type: 'scroll',
            }
        );
        let mark_point = {
          data: []
        };

        let data = [null] // default. Used as indicator for missing data

        if (series[index] == null) { // whole series to compare is missing. Happens if different metrics where captured
            mark_point.data.push({ name: 'Missing', coord: [0, 0], value: 'Missing Data', label: { show: true } })
        } else { // single runs have missing metrics. Happens if run ended prematurely in earlier phase or did not run at all
            data = series[index]
            for (let i = 0; i < series[index].length; i++) {
                if (series[index][i] == null) {
                    mark_point.data.push({ name: 'Missing', coord: [i, 0], value: 'Missing Data', label: { show: true } })
                }
            }
        }


        options.series.push(
            {
                type: chart_type,
                data: data,
                xAxisIndex: index,
                yAxisIndex:index,
                markLine: {
                    precision: 4, // generally annoying that precision is by default 2. Wrong AVG if values are smaller than 0.001 and no autoscaling!
                    data: [ {type: "average",label: {formatter: "Mean:\n{c}"}}]
                },
                markPoint: mark_point,
            },
        );
        if (mark_area != null) {
            options['series'][index]['markArea'] = {
                data: [
                    [
                        { name: mark_area[index].name, yAxis: mark_area[index].top }, // a name in one item is apprently enough ...
                        { yAxis: mark_area[index].bottom }
                    ]
                ]
            };
        }

    })
    options.yAxis[0].axisLabel = {show: true};
    options.yAxis[0].name = `Unit: [${y_axis_name}]`;

    return options;
}

const calculateMA = (series, factor) => {
  var result = [];
  factor = Math.round(factor)

  for (let i = 0, len = series.length; i < len; i++) {
    if (i < factor - 1) { // first full window of factor values ends at index factor - 1
      result.push('-');
      continue;
    }
    var sum = 0;
    for (let j = 0; j < factor; j++) {
      sum += series[i - j].value;
    }
    result.push(sum / factor);
  }
  return result;
}

const getLineBarChartOptions = (legend, labels, series, x_axis_name=null, y_axis_name='', x_axis='time', mark_area=null, no_toolbox=false, graphic=null, moving_average=false, show_x_axis_label=true, stddev=false) => {

    if(Object.keys(series).length == 0) {
        return {graphic: getChartGraphic("No energy reporter active")};
    }

   let tooltip_trigger = (series[0].type=='line') ? 'axis' : 'item';

   if(moving_average) {
       legend.push('Moving Average (5)')
       series.push({
          name: 'Moving Average (5)',
          type: 'line',
          data: calculateMA(series[0].data, 5),
          smooth: true,
          lineStyle: {
            opacity: 1,
            color: 'red'
          }
       })
   }

   if(stddev) {
       const [ mean, stddev ] = calculateStatistics(series[0].data);

       legend.push('Stddev')
       series.push({
            name: 'Stddev',
            type: 'line',
            markArea: {
                label: {
                    show: true,
                    name: "MarkArea",
                    position: 'top'
                },
                data: [
                    [
                        { yAxis: mean + stddev, name: `StdDev: ${stddev.toFixed(2)} (${mean !== 0 ? `${(stddev/mean * 100).toFixed(2)} %` : 'N/A'})`},
                        { yAxis: mean - stddev},
                    ]

                ],
            }
        });
   }


   let options =  {
        tooltip: { trigger: tooltip_trigger },
        grid: {
                left: '0%',
                right: 70,
                bottom: 5,
                containLabel: true
        },
        xAxis: {
            name: x_axis_name,
            type: x_axis,
            splitLine: {show: false},
            data: labels,
            axisLabel: {
                show: show_x_axis_label,
                interval: 0,
                rotate: 45,
                overflow: 'truncate',
                ellipsis: '…',  // optional, default is '...'
                width: 100,  // maximum width in pixels
            },
            axisPointer: {
                show: true,
                type: 'line',
                snap: true,
                label: { show: false },
            },
        },
        yAxis: {
            name: `Unit: [${y_axis_name}]`,
            type: 'value',
            splitLine: {show: true}
        },
        series: series,
        animation: false,
        graphic: graphic,
        legend: {
            data: legend,
            top: 0,
            type: 'scroll'
        }
    };
    if (mark_area != null) {
        options['series'][0]['markArea'] = { // series is an array. markArea must be set on a series object
            data: [
                [
                    { name: mark_area[0].name, yAxis: mark_area[0].top }, // a name in one item is apprently enough ...
                    { yAxis: mark_area[0].bottom }
                ]
            ]
        }
    }
    if (no_toolbox == false) {
        options['toolbox'] = {
            itemSize: 25,
            top: 15,
            feature: {
                dataZoom: {
                    yAxisIndex: 'none'
                },
                restore: {}
            }
        }
    }

    return options;
}

const getPieChartOptions = (title, data) => {
    return {
        tooltip: {
            trigger: 'item'
        },
        toolbox: {
            show: false,
        },
        title: {
          left: 'center',
          text: title
        },
        series: [
            {
                name: title,
                type: 'pie',
                radius: [30, 100],
                center: ['50%', '50%'],
                roseType: 'radius',
                itemStyle: {
                    borderRadius: 2
                },
                data: data
            }
        ]
    };
}

const getChartGraphic = (text, top = 'center', left= 'center') => {
    return {
        type: 'group',
        top: top,
        left: left,
        draggable: true,
        children: [
          {
            type: 'rect',
            top: 'center',
            left: 'center',
            z: 100,
            shape: {
              height: 20,
              width: 250,

            },
            style: {
                fill: 'white',
                stroke: '#999',
                lineWidth: 2,
                shadowBlur: 8,
                shadowOffsetX: 3,
                shadowOffsetY: 3,
                shadowColor: 'rgba(0,0,0,0.3)',

              },
          },
          {
            type: 'text',
            top: 'center',
            left: 'center',
            z: 101,
            style: {
                  text: text,
                  fontSize: 14,
                  fontWeight: 'bold',
                  lineDash: [0, 200],
                  lineDashOffset: 0,
                  fill: 'black',
                  stroke: '#000',
                  lineWidth: 1
            }
          }
        ]
      }
}

function moveRight(e) {
    let el = e.currentTarget.closest(".statistics-chart-card")
    const next = el.nextElementSibling; // nextSibling can be a whitespace text node, which made the move a no-op
    if (!next) return;
    next.after(el)
    window.dispatchEvent(new Event('resize'));
}

function moveToLast(e) {
    let el = e.currentTarget.closest(".statistics-chart-card")
    const last = el.parentNode.lastElementChild;
    last.after(el)
    window.dispatchEvent(new Event('resize'));
}

function moveLeft(e) {
    let el = e.currentTarget.closest(".statistics-chart-card")
    const previous = el.previousElementSibling;
    if (!previous) return;
    previous.before(el)
    window.dispatchEvent(new Event('resize'));
}

function moveToFirst(e) {
    let el = e.currentTarget.closest(".statistics-chart-card")
    const first = el.parentNode.firstElementChild;
    first.before(el)
    window.dispatchEvent(new Event('resize'));
}

function toggleWidth(e) {
    let chart = e.currentTarget.closest(".statistics-chart-card")
    let icon = e.currentTarget.firstChild

    chart.classList.toggle("full-width")
    if (chart.classList.contains("full-width"))
    {
        icon.classList.remove("expand")
        icon.classList.add("compress")
    }
    else
    {
        icon.classList.remove("compress")
        icon.classList.add("expand")
    }

    window.dispatchEvent(new Event('resize'));
}

function movers(e) {
    let icons = e.currentTarget.closest(".content").querySelector('.chart-navigation-icon')
    icons.classList.toggle("hide")
}

const createChartContainer = (container, title) => {
    const chart_node = document.createElement("div")
    chart_node.classList.add("card");
    chart_node.classList.add('statistics-chart-card')
    chart_node.classList.add('print-page-break')
    chart_node.classList.add('ui')

    chart_node.innerHTML = `
        <div class="content">
            <div class="ui left floated chart-title">
                ${title}
            </div>
            <div class="ui right floated icon buttons">
                <button class="ui button toggle-width"><i class="expand icon toggle-icon"></i></button>
            </div>
            <div class="ui right floated icon buttons">
                <button class="ui button movers"><i class="arrows alternate icon"></i></button>
            </div>

            <div class="ui right floated icon buttons chart-navigation-icon hide">
                <button class="ui button move-first"><i class="angle double left icon"></i></button>
                <button class="ui button move-left"><i class="angle left icon"></i></button>
                <button class="ui button move-right"><i class="angle right icon"></i></button>
                <button class="ui button move-last"><i class="angle double right icon"></i></button>
            </div>
            <div class="description">
                <div class="statistics-chart"></div>
            </div>
        </div>`;

    document.querySelector(container).appendChild(chart_node)

    chart_node.querySelector('.toggle-width').addEventListener("click", toggleWidth, false);
    chart_node.querySelector('.movers').addEventListener("click", movers, false);
    chart_node.querySelector('.move-first').addEventListener("click", moveToFirst, false);
    chart_node.querySelector('.move-left').addEventListener("click", moveLeft, false);
    chart_node.querySelector('.move-right').addEventListener("click", moveRight, false);
    chart_node.querySelector('.move-last').addEventListener("click", moveToLast, false);


    return chart_node.querySelector('.statistics-chart');
}

const displayKeyMetricsRadarChart = (legend, labels, data, phase) => {

    let chartDom = document.querySelector(`.ui.tab[data-tab='${phase}'] .radar-chart .statistics-chart`);
    document.querySelector(`.ui.tab[data-tab='${phase}'] .radar-chart .chart-title`).innerText = RADAR_CHART_TITLE;
    let myChart = echarts.init(chartDom);
    labels = labels.map((el) => { return {name: el}})
    let series = data.map((el, idx) => { return {name: legend[idx], value: el}})

    let options = {
      legend: {
        data: legend,
        top: 0,
        type: 'scroll',
      },
      radar: {
        shape: 'circle',
        indicator: labels,
        radius: '70%',
        center: ['50%', '55%'], // Adjust the vertical position (y-axis) as needed
      },
      series: [
        {
          name: 'TODO',
          type: 'radar',
          areaStyle: {},
          data: series
        }
      ]
    };
    options && myChart.setOption(options);

    // set callback when ever the user changes the viewport
    // we need to use jQuery here and not Vanilla JS to not overwrite but add multiple resize callbacks
    $(window).on('resize', () =>  {
        myChart.resize();
    });
}

const removeKeyMetricsRadarChart = (phase) => {
    document.querySelector(`.ui.tab[data-tab='${phase}'] .bar-chart`).classList.add('single')
    document.querySelector(`.ui.tab[data-tab='${phase}'] .radar-chart`).remove()
}

const displayKeyMetricsBarChart = (legend, labels, data, phase, unit) => {

    let series = data.map((el, idx) => { return {type: "bar", name: legend[idx], data: el}})
    let chartDom = document.querySelector(`.ui.tab[data-tab='${phase}'] .bar-chart .statistics-chart`);
    document.querySelector(`.ui.tab[data-tab='${phase}'] .bar-chart .chart-title`).innerText = TOP_BAR_CHART_TITLE;

    let myChart = echarts.init(chartDom);
    let options = getLineBarChartOptions(null, labels, series, null, unit, 'category', null, true);
    myChart.setOption(options);

    // set callback when ever the user changes the viewport
    // we need to use jQuery here and not Vanilla JS to not overwrite but add multiple resize callbacks
    $(window).on('resize', () =>  {
        myChart.resize();
    });
}


/*
    Currently broken and unused, cause pie chart is misleading in suggesting a hidden "total"
*/
const displayKeyMetricsPieChart = () => {
    let chartDom = document.querySelector(`.ui.tab[data-tab='${phase}'] .pie-chart`);
    let myChart = echarts.init(chartDom);
    let options = getPieChartOptions('Energy distribution of measured metrics', data);
    myChart.setOption(options);

    // set callback when ever the user changes the viewport
    // we need to use jQuery here and not Vanilla JS to not overwrite but add multiple resize callbacks
    $(window).on('resize', () =>  {
        myChart.resize();
    });
}


// TODO
const displayKeyMetricsEmbodiedCarbonChart = (phase) => {
    let chartDom = document.querySelector(`.ui.tab[data-tab='${phase}'] .embodied-chart .statistics-chart`);
    document.querySelector(`.ui.tab[data-tab='${phase}'] .embodied-chart .chart-title`).innerText = 'Embodied carbon vs. Usage Phase';

    let myChart = echarts.init(chartDom);
    let series = [
          {
              name: 'Embodied carbon',
              type: 'bar',
              emphasis: {
                  focus: 'series'
              },
              data: ['N/A']
          },
          {
              name: 'Usage Phase',
              type: 'bar',
              stack: 'total',
              emphasis: {
                  focus: 'series'
              },
              data: ['N/A']
          }
      ];
    let options = getLineBarChartOptions(null, ['Phases'], series);
    myChart.setOption(options);

    // set callback when ever the user changes the viewport
    // we need to use jQuery here and not Vanilla JS to not overwrite but add multiple resize callbacks
    $(window).on('resize', () =>  {
        myChart.resize();
    });

}

const displayTotalChart = (legend, labels, data, unit) => {
    const chartDom = document.querySelector(`#total-phases-data .bar-chart .statistics-chart`);
    document.querySelector(`#total-phases-data .bar-chart .chart-title`).innerText = TOTAL_CHART_BOTTOM_TITLE;

    const myChart = echarts.init(chartDom);

    const series = [];

    for (let key in data) {
        const mark_point_data = []
        for (let i = 0; i < data[key].length; i++) {
            if (data[key][i] == null) {
                mark_point_data.push({ name: 'Missing', coord: [i, 0], value: 'Missing Data', label: { show: true } })
            }
        }
        series.push({
              name: key,
              type: 'bar',
              emphasis: {
                focus: 'series'
              },
              data: data[key],
              markPoint: {data: mark_point_data}
        })
    }


    const options = getLineBarChartOptions(null, labels, series, null, unit, 'category', null, false)

    myChart.setOption(options);
        // set callback when ever the user changes the viewport
    // we need to use jQuery here and not Vanilla JS to not overwrite but add multiple resize callbacks
    $(window).on('resize', () =>  {
        myChart.resize();
    });


}


const displayCompareChart = (phase, title, y_axis_name, legend, data, mark_area=null, graphic=null, comparison_details=null, comparison_identifiers=null) => {
    const element = createChartContainer(`.ui.tab[data-tab='${phase}'] .compare-chart-container`, title);
    const myChart = echarts.init(element);
    let options = getCompareChartOptions(legend, data, 'bar', 'category', y_axis_name, mark_area, graphic, comparison_details, comparison_identifiers);
    myChart.setOption(options);
    // set callback when ever the user changes the viewport
    // we need to use jQuery here and not Vanilla JS to not overwrite but add multiple resize callbacks
    $(window).on('resize', () =>  {
        myChart.resize();
    });

}
