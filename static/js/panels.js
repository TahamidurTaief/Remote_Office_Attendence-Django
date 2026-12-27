/* What fields and shared dialogs open: lists, calendars, the location dialog. Drawn when first needed, because written into the page
   each field made it 5 to 14 KB larger. Tailwind reads the class names here too. */
(function () {
  const panels = {
    select: `<div x-show="open" x-transition:enter="transition ease-out duration-100" x-transition:enter-start="opacity-0 scale-95" x-transition:enter-end="opacity-100 scale-100" x-transition:leave="transition ease-in duration-75" x-transition:leave-start="opacity-100 scale-100" x-transition:leave-end="opacity-0 scale-95" :class="dropUp ? 'bottom-full mb-1' : 'top-full mt-1'" class="absolute z-[100] w-full rounded-[4px] overflow-hidden flex flex-col focus:outline-none shadow-xl" style="background: var(--surface); border: 1px solid var(--border); box-shadow: var(--shadow-md); display: none;">
<div class="px-2 py-1.5 border-b flex items-center gap-1.5" style="background: var(--surface-2); border-color: var(--border)">
<svg class="w-3.5 h-3.5 flex-shrink-0" style="color: var(--text-muted)" fill="none" viewBox="0 0 24 24" stroke="currentColor">
<path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M21 21l-6-6m2-5a7 7 0 11-14 0 7 7 0 0114 0z" />
</svg>
<input type="text" x-ref="searchInput" x-model="search" @input="activeIndex = -1" @keydown.down.prevent="navigateOptions('down')" @keydown.up.prevent="navigateOptions('up')" @keydown.enter.prevent="selectActive()" @keydown.escape.prevent.stop="open = false" placeholder="Search..." class="w-full bg-transparent text-[12px] border-none p-0 focus:ring-0 focus:outline-none" style="color: var(--text)" @click.stop />
</div>
<div x-ref="listContainer" class="overflow-y-auto max-h-48 py-1">
<template x-for="(opt, idx) in filteredOptions" :key="opt.value + '_' + idx">
<div>
<div x-show="opt.group && (idx === 0 || filteredOptions[idx - 1].group !== opt.group)" class="px-3 pt-2 pb-1 text-[10px] font-bold uppercase tracking-wider text-slate-400 dark:text-slate-500 bg-slate-50/80 dark:bg-slate-800/40 select-none border-y border-slate-100 dark:border-slate-800" x-text="opt.group"></div>
<button type="button" @click="selectOption(opt.value)" class="w-full text-left px-3 py-1.5 text-[12px] flex items-center justify-between cursor-pointer transition-colors" :style="selectedValue === opt.value ? 'background: var(--primary-light); color: var(--primary); font-weight: 600;' : activeIndex === idx ? 'background: var(--surface-2); color: var(--text);' : 'color: var(--text);'" :data-active="activeIndex === idx">
<span x-text="opt.label" class="truncate"></span>
<svg x-show="selectedValue === opt.value" class="w-3.5 h-3.5 flex-shrink-0" style="color: var(--primary)" fill="none" viewBox="0 0 24 24" stroke="currentColor">
<path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M5 13l4 4L19 7" />
</svg>
</button>
</div>
</template>
<div x-show="filteredOptions.length === 0" class="px-3 py-2 text-[12px] text-center italic" style="color: var(--text-muted)"> No matches found </div>
</div>
</div>`,
    date: `<div x-show="open" x-cloak x-transition:enter="transition ease-out duration-100" x-transition:enter-start="opacity-0 scale-95" x-transition:enter-end="opacity-100 scale-100" x-transition:leave="transition ease-in duration-75" x-transition:leave-start="opacity-100 scale-100" x-transition:leave-end="opacity-0 scale-95" class="absolute z-[250] mt-1 w-72 p-3 rounded-xl shadow-2xl border bg-white dark:bg-slate-900 border-slate-200 dark:border-slate-800">
<div class="flex items-center justify-between gap-1 mb-3 pb-2 border-b border-slate-100 dark:border-slate-800">
<div class="flex items-center gap-1.5 min-w-0">
<select x-model.number="month" @change="generateCalendar(); viewMode = 'days';" class="text-xs font-bold bg-slate-50 dark:bg-slate-800 text-slate-800 dark:text-white border border-slate-200 dark:border-slate-700 rounded-lg px-2 py-1 focus:outline-none focus:ring-1 focus:ring-primary">
<template x-for="(mName, idx) in monthNames" :key="idx">
<option :value="idx" x-text="mName" class="bg-white dark:bg-slate-800 text-slate-800 dark:text-slate-200"></option>
</template>
</select>
<select x-model.number="year" @change="generateCalendar(); viewMode = 'days';" class="text-xs font-bold bg-slate-50 dark:bg-slate-800 text-slate-800 dark:text-white border border-slate-200 dark:border-slate-700 rounded-lg px-2 py-1 focus:outline-none focus:ring-1 focus:ring-primary">
<template x-for="y in yearsList" :key="y">
<option :value="y" x-text="y" class="bg-white dark:bg-slate-800 text-slate-800 dark:text-slate-200"></option>
</template>
</select>
</div>
<div class="flex items-center gap-1 shrink-0">
<button type="button" @click="viewMode = (viewMode === 'days' ? 'months' : (viewMode === 'months' ? 'years' : 'days'))" class="p-1 text-[11px] font-bold rounded-lg hover:bg-slate-100 dark:hover:bg-slate-800 text-primary" title="Toggle Year/Month Grid View">
<span x-text="viewMode === 'days' ? 'Grid' : (viewMode === 'months' ? 'Years' : 'Days')"></span>
</button>
<button type="button" @click="prev()" class="p-1 rounded-lg hover:bg-slate-100 dark:hover:bg-slate-800 text-slate-500">
<i data-lucide="chevron-left" class="w-4 h-4"></i>
</button>
<button type="button" @click="next()" class="p-1 rounded-lg hover:bg-slate-100 dark:hover:bg-slate-800 text-slate-500">
<i data-lucide="chevron-right" class="w-4 h-4"></i>
</button>
</div>
</div>
<div x-show="viewMode === 'days'">
<div class="grid grid-cols-7 gap-1 text-center mb-1">
<template x-for="d in days">
<div class="text-[10px] font-bold text-slate-400 dark:text-slate-500 uppercase py-0.5" x-text="d"></div>
</template>
</div>
<div class="grid grid-cols-7 gap-1 text-center">
<template x-for="blank in blankDays">
<div class="h-7"></div>
</template>
<template x-for="day in dayList" :key="day">
<button type="button" @click="selectDate(day)" class="h-7 text-xs rounded-lg flex items-center justify-center font-medium transition-colors" :class="isSelected(day) ? 'bg-primary text-white font-bold' : 'hover:bg-slate-100 dark:hover:bg-slate-800 text-slate-700 dark:text-slate-200'" x-text="day">
</button>
</template>
</div>
</div>
<div x-show="viewMode === 'months'" class="grid grid-cols-3 gap-2 py-2">
<template x-for="(mShort, idx) in monthShortNames" :key="idx">
<button type="button" @click="selectMonth(idx)" class="py-2 text-xs font-semibold rounded-lg transition-colors text-center" :class="month === idx ? 'bg-primary text-white font-bold' : 'hover:bg-slate-100 dark:hover:bg-slate-800 text-slate-700 dark:text-slate-200'" x-text="mShort">
</button>
</template>
</div>
<div x-show="viewMode === 'years'" class="grid grid-cols-3 gap-2 py-2">
<template x-for="y in yearGrid" :key="y">
<button type="button" @click="selectYear(y)" class="py-2 text-xs font-semibold rounded-lg transition-colors text-center" :class="year === y ? 'bg-primary text-white font-bold' : 'hover:bg-slate-100 dark:hover:bg-slate-800 text-slate-700 dark:text-slate-200'" x-text="y">
</button>
</template>
</div>
<div class="flex items-center justify-between border-t border-slate-100 dark:border-slate-800 mt-2.5 pt-2 text-xs">
<button type="button" @click="clearDate()" class="text-slate-400 hover:text-slate-600 dark:hover:text-slate-300 font-medium">Clear</button>
<button type="button" @click="selectToday()" class="text-primary font-bold hover:underline">Today</button>
</div>
</div>`,
    datetime: `<div x-show="open" x-transition:enter="transition ease-out duration-150" x-transition:enter-start="opacity-0 scale-95 -translate-y-1" x-transition:enter-end="opacity-100 scale-100 translate-y-0" x-transition:leave="transition ease-in duration-100" x-transition:leave-start="opacity-100 scale-100" x-transition:leave-end="opacity-0 scale-95" @click.stop class="absolute top-full left-0 mt-1 z-[300] select-none rounded-[4px]" style="min-width: 280px; padding: 10px; background: var(--surface); border: 1px solid var(--border); box-shadow: var(--shadow-md);" x-cloak>
<div class="flex items-center justify-between mb-2" x-show="viewMode === 'days'">
<button type="button" @click="prevMonth()" class="w-6 h-6 flex items-center justify-center rounded transition-colors" style="background:transparent; border:none; cursor:pointer; color:var(--text-secondary)" onmouseover="this.style.background='var(--surface-2)'" onmouseout="this.style.background='transparent'">
<i data-lucide="chevron-left" class="w-3.5 h-3.5"></i>
</button>
<div class="flex items-center gap-1">
<button type="button" @click="viewMode = 'months'" class="px-2 py-0.5 rounded text-[12px] font-semibold transition-colors" style="border:none; background:transparent; cursor:pointer; color:var(--text)" onmouseover="this.style.background='var(--surface-2)'" onmouseout="this.style.background='transparent'" x-text="monthName"></button>
<button type="button" @click="viewMode = 'years'" class="px-2 py-0.5 rounded text-[12px] font-semibold transition-colors" style="border:none; background:transparent; cursor:pointer; color:var(--text)" onmouseover="this.style.background='var(--surface-2)'" onmouseout="this.style.background='transparent'" x-text="displayYear"></button>
</div>
<button type="button" @click="nextMonth()" class="w-6 h-6 flex items-center justify-center rounded transition-colors" style="background:transparent; border:none; cursor:pointer; color:var(--text-secondary)" onmouseover="this.style.background='var(--surface-2)'" onmouseout="this.style.background='transparent'">
<i data-lucide="chevron-right" class="w-3.5 h-3.5"></i>
</button>
</div>
<div x-show="viewMode === 'months'" class="mb-1">
<div class="flex items-center justify-between mb-2">
<button type="button" @click="viewMode = 'years'" class="text-[12px] font-semibold px-2 py-0.5 rounded" style="border:none; background:transparent; cursor:pointer; color:#1C1E21" onmouseover="this.style.background='rgba(24,119,242,0.07)'" onmouseout="this.style.background='transparent'" x-text="displayYear"></button>
<div class="flex gap-1">
<button type="button" @click="displayYear--" class="w-6 h-6 flex items-center justify-center rounded" style="border:none; background:transparent; cursor:pointer; color:#65676B" onmouseover="this.style.background='rgba(24,119,242,0.07)'" onmouseout="this.style.background='transparent'">
<i data-lucide="chevron-left" class="w-3.5 h-3.5"></i>
</button>
<button type="button" @click="displayYear++" class="w-6 h-6 flex items-center justify-center rounded" style="border:none; background:transparent; cursor:pointer; color:#65676B" onmouseover="this.style.background='rgba(24,119,242,0.07)'" onmouseout="this.style.background='transparent'">
<i data-lucide="chevron-right" class="w-3.5 h-3.5"></i>
</button>
</div>
</div>
<div class="grid grid-cols-3 gap-1">
<template x-for="(mn, idx) in ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec']" :key="idx">
<button type="button" @click="selectMonth(idx)" class="py-1.5 rounded text-[11px] font-medium transition-colors" :style="idx === displayMonth ? 'background:#1877F2; color:white; border:none; cursor:pointer' : 'background:transparent; color:#65676B; border:none; cursor:pointer'" onmouseover="if(this.style.background!=='rgb(24, 119, 242)') this.style.background='rgba(24,119,242,0.07)'" onmouseout="if(this.style.background!=='rgb(24, 119, 242)') this.style.background='transparent'" x-text="mn"></button>
</template>
</div>
</div>
<div x-show="viewMode === 'years'" class="mb-1">
<div class="flex items-center justify-between mb-2">
<button type="button" @click="displayYear -= 12" class="w-6 h-6 flex items-center justify-center rounded" style="border:none; background:transparent; cursor:pointer; color:#65676B" onmouseover="this.style.background='rgba(24,119,242,0.07)'" onmouseout="this.style.background='transparent'">
<i data-lucide="chevron-left" class="w-3.5 h-3.5"></i>
</button>
<span class="text-[12px] font-semibold" style="color:#1C1E21" x-text="\`\${yearRange[0]}–\${yearRange[11]}\`"></span>
<button type="button" @click="displayYear += 12" class="w-6 h-6 flex items-center justify-center rounded" style="border:none; background:transparent; cursor:pointer; color:#65676B" onmouseover="this.style.background='rgba(24,119,242,0.07)'" onmouseout="this.style.background='transparent'">
<i data-lucide="chevron-right" class="w-3.5 h-3.5"></i>
</button>
</div>
<div class="grid grid-cols-3 gap-1">
<template x-for="y in yearRange" :key="y">
<button type="button" @click="selectYear(y)" class="py-1.5 rounded text-[11px] font-medium transition-colors" :style="y === displayYear ? 'background:#1877F2; color:white; border:none; cursor:pointer' : 'background:transparent; color:#65676B; border:none; cursor:pointer'" onmouseover="if(this.style.background!=='rgb(24, 119, 242)') this.style.background='rgba(24,119,242,0.07)'" onmouseout="if(this.style.background!=='rgb(24, 119, 242)') this.style.background='transparent'" x-text="y"></button>
</template>
</div>
</div>
<div x-show="viewMode === 'days'">
<div class="grid grid-cols-7 mb-1">
<template x-for="d in ['Su','Mo','Tu','We','Th','Fr','Sa']" :key="d">
<div class="text-center text-[10px] font-semibold py-1" style="color:#B0B3B8" x-text="d"></div>
</template>
</div>
<div class="grid grid-cols-7 gap-px">
<template x-for="blank in firstWeekday" :key="'e_'+blank">
<div></div>
</template>
<template x-for="day in daysInMonth" :key="day">
<button type="button" @click="selectDay(day)" class="w-full aspect-square flex items-center justify-center rounded text-[11px] font-medium transition-colors" :style="isSelected(day) ? 'background:#1877F2; color:#fff; border:none; cursor:pointer' : isToday(day) ? 'background:rgba(24,119,242,0.10); color:#1877F2; border:none; cursor:pointer; font-weight:700' : 'background:transparent; color:#65676B; border:none; cursor:pointer'" onmouseover="if(!this.style.background.includes('119')) this.style.background='rgba(24,119,242,0.07)'" onmouseout="if(!this.style.background.includes('119, 242)') && !this.style.background.includes('0.10')) this.style.background='transparent'" x-text="day"></button>
</template>
</div>
</div>
<template x-if="showTime && viewMode === 'days'">
<div class="mt-3 pt-3 flex items-center justify-center gap-2" style="border-top: 1px solid rgba(228,230,235,0.5)">
<div class="flex flex-col items-center gap-0.5">
<button type="button" @click="hour = hour>= 12 ? 1 : hour + 1" class="w-6 h-5 flex items-center justify-center rounded" style="border:none; background:transparent; cursor:pointer; color:#65676B" onmouseover="this.style.background='rgba(24,119,242,0.07)'" onmouseout="this.style.background='transparent'">
<i data-lucide="chevron-up" class="w-3 h-3"></i>
</button>
<span class="text-[14px] font-bold w-7 text-center tabular-nums" style="color:#1C1E21" x-text="String(hour).padStart(2,'0')"></span>
<button type="button" @click="hour = hour <= 1 ? 12 : hour - 1" class="w-6 h-5 flex items-center justify-center rounded" style="border:none; background:transparent; cursor:pointer; color:#65676B" onmouseover="this.style.background='rgba(24,119,242,0.07)'" onmouseout="this.style.background='transparent'">
<i data-lucide="chevron-down" class="w-3 h-3"></i>
</button>
</div>
<span class="text-[16px] font-bold" style="color:#1C1E21">:</span>
<div class="flex flex-col items-center gap-0.5">
<button type="button" @click="minute = minute>= 59 ? 0 : minute + 1" class="w-6 h-5 flex items-center justify-center rounded" style="border:none; background:transparent; cursor:pointer; color:#65676B" onmouseover="this.style.background='rgba(24,119,242,0.07)'" onmouseout="this.style.background='transparent'">
<i data-lucide="chevron-up" class="w-3 h-3"></i>
</button>
<span class="text-[14px] font-bold w-7 text-center tabular-nums" style="color:#1C1E21" x-text="String(minute).padStart(2,'0')"></span>
<button type="button" @click="minute = minute <= 0 ? 59 : minute - 1" class="w-6 h-5 flex items-center justify-center rounded" style="border:none; background:transparent; cursor:pointer; color:#65676B" onmouseover="this.style.background='rgba(24,119,242,0.07)'" onmouseout="this.style.background='transparent'">
<i data-lucide="chevron-down" class="w-3 h-3"></i>
</button>
</div>
<div class="flex flex-col gap-0.5 ml-1">
<button type="button" @click="ampm = 'AM'" class="px-2 py-1 rounded text-[11px] font-semibold transition-colors" :style="ampm === 'AM' ? 'background:#1877F2; color:white; border:none; cursor:pointer' : 'background:rgba(228,230,235,0.4); color:#65676B; border:none; cursor:pointer'"> AM </button>
<button type="button" @click="ampm = 'PM'" class="px-2 py-1 rounded text-[11px] font-semibold transition-colors" :style="ampm === 'PM' ? 'background:#1877F2; color:white; border:none; cursor:pointer' : 'background:rgba(228,230,235,0.4); color:#65676B; border:none; cursor:pointer'"> PM </button>
</div>
</div>
</template>
<div x-show="showTime && viewMode === 'days'" class="flex gap-2 mt-3">
<button type="button" @click="open = false; selectedDay = null; selectedMonth = null; selectedYear = null" class="flex-1 ft-btn ft-btn-secondary ft-btn-sm">Clear</button>
<button type="button" @click="confirm()" class="flex-1 ft-btn ft-btn-primary ft-btn-sm">Apply</button>
</div>
<div x-show="!showTime && viewMode === 'days'" class="flex justify-center mt-2">
<button type="button" @click="selectDay(today.getDate()); displayMonth = today.getMonth(); displayYear = today.getFullYear()" class="text-[11px] font-medium px-2 py-1 rounded" style="color:#1877F2; border:none; background:transparent; cursor:pointer" onmouseover="this.style.background='rgba(24,119,242,0.07)'" onmouseout="this.style.background='transparent'"> Today </button>
</div>
</div>`,
    wave: `<template x-teleport="body">
<div x-show="hovering && !open && !isDragging" x-transition:enter="transition ease-out duration-700" x-transition:enter-start="opacity-0 scale-105" x-transition:enter-end="opacity-100 scale-100" x-transition:leave="transition ease-in duration-500" x-transition:leave-start="opacity-100 scale-100" x-transition:leave-end="opacity-0 scale-105" class="fixed inset-0 pointer-events-none z-[85] overflow-hidden" x-cloak>
<div class="absolute inset-0 bg-orange-500/5 backdrop-blur-[0.5px] shadow-[inset_0_0_100px_rgba(249,115,22,0.08)]"></div>
<div class="absolute -top-32 -left-32 w-[650px] h-[650px] rounded-full bg-orange-500/10 blur-3xl animate-pulse" style="animation-duration: 6s;"></div>
<div class="absolute -top-32 -right-32 w-[500px] h-[500px] rounded-full bg-red-500/5 blur-3xl animate-pulse" style="animation-duration: 8s; animation-delay: 1.5s;"></div>
<div class="absolute -bottom-32 -left-32 w-[550px] h-[550px] rounded-full bg-orange-500/5 blur-3xl animate-pulse" style="animation-duration: 7s; animation-delay: 3s;"></div>
<div class="absolute -bottom-32 -right-32 w-[450px] h-[450px] rounded-full bg-red-500/5 blur-3xl animate-pulse" style="animation-duration: 9s; animation-delay: 0.5s;"></div>
<div class="absolute bottom-20 right-6 flex items-center gap-2 px-3.5 py-1.5 rounded-full bg-white/95 dark:bg-slate-900/95 border border-orange-500/40 shadow-2xl backdrop-blur-xl animate-bounce max-w-[calc(100vw-3rem)]" style="animation-duration: 2.2s;">
<span class="relative flex h-2 w-2 shrink-0">
<span class="animate-ping absolute inline-flex h-full w-full rounded-full bg-red-400 opacity-75"></span>
<span class="relative inline-flex rounded-full h-2 w-2 bg-orange-500"></span>
</span>
<span class="text-[11px] font-bold text-orange-600 dark:text-orange-400 truncate"> TaiefLab AI Assistant Ready </span>
<i data-lucide="sparkles" class="w-3.5 h-3.5 text-orange-500 animate-spin shrink-0" style="animation-duration: 5s;"></i>
</div>
</div>
</template>`,
    time: `<div x-show="open" x-transition:enter="transition ease-out duration-100" x-transition:enter-start="opacity-0 scale-95" x-transition:enter-end="opacity-100 scale-100" x-transition:leave="transition ease-in duration-75" x-transition:leave-start="opacity-100 scale-100" x-transition:leave-end="opacity-0 scale-95" @click.stop class="absolute top-full left-0 mt-1 z-[100] rounded-[4px] p-3 flex flex-col items-center gap-3 focus:outline-none w-44" style="background: var(--surface); border: 1px solid var(--border); box-shadow: var(--shadow-md); display: none;">
<div class="flex items-center justify-center gap-2">
<div class="flex flex-col items-center gap-0.5">
<button type="button" @click="hour = hour>= 12 ? 1 : hour + 1" class="w-6 h-5 flex items-center justify-center rounded hover:bg-opacity-20 border-none bg-transparent cursor-pointer" style="color: var(--text-secondary)">
<svg class="w-3 h-3" fill="none" viewBox="0 0 24 24" stroke="currentColor"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M5 15l7-7 7 7" /></svg>
</button>
<span class="text-[14px] font-bold w-7 text-center tabular-nums" style="color: var(--text)" x-text="String(hour).padStart(2,'0')"></span>
<button type="button" @click="hour = hour <= 1 ? 12 : hour - 1" class="w-6 h-5 flex items-center justify-center rounded hover:bg-opacity-20 border-none bg-transparent cursor-pointer" style="color: var(--text-secondary)">
<svg class="w-3 h-3" fill="none" viewBox="0 0 24 24" stroke="currentColor"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M19 9l-7 7-7-7" /></svg>
</button>
</div>
<span class="text-[14px] font-bold" style="color: var(--text)">:</span>
<div class="flex flex-col items-center gap-0.5">
<button type="button" @click="minute = minute>= 59 ? 0 : minute + 1" class="w-6 h-5 flex items-center justify-center rounded hover:bg-opacity-20 border-none bg-transparent cursor-pointer" style="color: var(--text-secondary)">
<svg class="w-3 h-3" fill="none" viewBox="0 0 24 24" stroke="currentColor"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M5 15l7-7 7 7" /></svg>
</button>
<span class="text-[14px] font-bold w-7 text-center tabular-nums" style="color: var(--text)" x-text="String(minute).padStart(2,'0')"></span>
<button type="button" @click="minute = minute <= 0 ? 59 : minute - 1" class="w-6 h-5 flex items-center justify-center rounded hover:bg-opacity-20 border-none bg-transparent cursor-pointer" style="color: var(--text-secondary)">
<svg class="w-3 h-3" fill="none" viewBox="0 0 24 24" stroke="currentColor"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M19 9l-7 7-7-7" /></svg>
</button>
</div>
<div class="flex flex-col gap-1 ml-1.5">
<button type="button" @click="ampm = 'AM'" class="px-2 py-0.5 rounded text-[10px] font-bold cursor-pointer transition-colors" :style="ampm === 'AM' ? 'background: var(--primary); color: white; border: none;' : 'background: var(--surface-2); color: var(--text-secondary); border: none;'"> AM </button>
<button type="button" @click="ampm = 'PM'" class="px-2 py-0.5 rounded text-[10px] font-bold cursor-pointer transition-colors" :style="ampm === 'PM' ? 'background: var(--primary); color: white; border: none;' : 'background: var(--surface-2); color: var(--text-secondary); border: none;'"> PM </button>
</div>
</div>
<div class="flex w-full gap-1.5">
<button type="button" @click="open = false" class="flex-1 px-2.5 py-1 text-[11px] font-medium rounded cursor-pointer border-none" style="background: var(--surface-2); color: var(--text-secondary)">Cancel</button>
<button type="button" @click="confirm()" class="flex-1 px-2.5 py-1 text-[11px] font-medium text-white rounded cursor-pointer border-none" style="background: var(--primary)">Apply</button>
</div>
</div>`,
    people: `<div x-show="open" x-transition:enter="transition ease-out duration-150" x-transition:enter-start="opacity-0" x-transition:enter-end="opacity-100" x-transition:leave="transition ease-in duration-100" x-transition:leave-start="opacity-100" x-transition:leave-end="opacity-0" @click="open = false" @keydown.escape.window="open = false" class="fixed inset-0 z-[250] flex items-center justify-center p-4" style="background: rgba(15, 20, 35, 0.35); backdrop-filter: blur(6px); -webkit-backdrop-filter: blur(6px);" x-cloak>
<div class="w-full overflow-hidden flex flex-col max-h-[85vh] border" style="max-width: 460px; border-radius: 10px; background: var(--surface); border-color: var(--border); color: var(--text); box-shadow: var(--shadow-lg);" @click.stop x-transition:enter="transition ease-out duration-150" x-transition:enter-start="opacity-0 scale-95 -translate-y-2" x-transition:enter-end="opacity-100 scale-100 translate-y-0" x-transition:leave="transition ease-in duration-100" x-transition:leave-start="opacity-100 scale-100" x-transition:leave-end="opacity-0 scale-95">
<div class="p-4 border-b space-y-3" style="border-color: rgba(228,230,235,0.6)">
<div class="flex items-center justify-between">
<h3 class="text-[13px] font-bold text-gray-900 flex items-center gap-2">
<i data-lucide="users" class="w-4 h-4 text-primary"></i> Select Employees </h3>
<button type="button" @click="open = false" class="w-6 h-6 rounded-full flex items-center justify-center text-gray-400 hover:bg-gray-100 transition-colors" style="border:none; background:transparent">
<i data-lucide="x" class="w-4 h-4"></i>
</button>
</div>
<div class="relative flex items-center">
<i data-lucide="search" class="absolute left-2.5 w-3.5 h-3.5 text-gray-400 pointer-events-none"></i>
<input type="text" x-ref="searchInput" x-model="search" placeholder="Search by name or ID…" class="ft-search-input w-full text-[12px]" style="padding-left: 28px">
</div>
</div>
<div class="p-2 overflow-y-auto flex-1 max-h-72 space-y-1 scrollbar-hide">
<template x-for="emp in filteredOptions" :key="emp.id">
<div @click="toggleEmployee(emp.id)" class="flex items-center justify-between p-2.5 rounded-md cursor-pointer transition-colors" :class="selectedIds.includes(emp.id) ? 'bg-primary-50 text-primary-700 font-semibold' : 'hover:bg-gray-50 text-gray-700'">
<div class="flex items-center gap-2.5 min-w-0">
<div class="w-7 h-7 rounded-full flex items-center justify-center text-[10px] font-bold shrink-0" :class="selectedIds.includes(emp.id) ? 'bg-primary text-white' : 'bg-gray-100 text-gray-600'" x-text="emp.label.charAt(0).toUpperCase()"></div>
<span class="text-[12px] truncate" x-text="emp.label"></span>
</div>
<div class="w-5 h-5 rounded border flex items-center justify-center shrink-0 transition-colors" :class="selectedIds.includes(emp.id) ? 'bg-primary border-primary text-white' : 'border-gray-300 bg-white'">
<template x-if="selectedIds.includes(emp.id)">
<i data-lucide="check" class="w-3 h-3"></i>
</template>
</div>
</div>
</template>
<template x-if="filteredOptions.length === 0">
<div class="py-8 text-center text-[12px] text-gray-400"> No employees match "<span x-text="search"></span>" </div>
</template>
</div>
<div class="p-3 border-t bg-gray-50/50 flex items-center justify-between shrink-0" style="border-color: rgba(228,230,235,0.6)">
<span class="text-[11px] text-gray-500 font-medium">
<span x-text="selectedIds.length"></span> selected </span>
<button type="button" @click="open = false" class="ft-btn ft-btn-primary ft-btn-sm"> Done </button>
</div>
</div>
</div>`,
    palette: `<div x-show="open"
x-transition:enter="transition ease-out duration-150"
x-transition:enter-start="opacity-0"
x-transition:enter-end="opacity-100"
x-transition:leave="transition ease-in duration-100"
x-transition:leave-start="opacity-100"
x-transition:leave-end="opacity-0"
@click="closePalette()"
class="ft-command-backdrop"
x-cloak>
<div class="ft-command-box border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 shadow-xl"
@click.stop
x-transition:enter="transition ease-out duration-150"
x-transition:enter-start="opacity-0 scale-95 -translate-y-2"
x-transition:enter-end="opacity-100 scale-100 translate-y-0"
x-transition:leave="transition ease-in duration-100"
x-transition:leave-start="opacity-100 scale-100"
x-transition:leave-end="opacity-0 scale-95"
@keydown.escape.prevent="closePalette()"
@keydown.arrow-down.prevent="moveDown()"
@keydown.arrow-up.prevent="moveUp()"
@keydown.enter.prevent="navigate()">
<div class="flex items-center gap-2.5 px-4 py-3 border-b border-slate-200 dark:border-slate-800 bg-transparent">
<i data-lucide="search" class="w-4 h-4 flex-shrink-0 text-slate-400"></i>
<input id="ft-cmd-input"
name="query"
type="text"
x-model="query"
:hx-get="$root.dataset.url"
hx-trigger="keyup changed delay:200ms"
hx-target="#search-results-list"
hx-sync="this:replace"
hx-indicator="#search-loading-indicator"
placeholder="Search roles, permissions, matrix, modules, employees, tasks..."
class="flex-1 bg-transparent outline-none text-[13px] border-0 p-0 ring-0 shadow-none font-normal text-slate-900 dark:text-slate-100 placeholder-slate-400">
<div id="search-loading-indicator" class="htmx-indicator flex items-center justify-center">
<span class="ft-spinner ft-spinner-sm"
role="status"
aria-label="Loading..."
style="
border-top-color: var(--primary);
">
</span>
</div>
<button type="button" @click="closePalette()"
class="px-2 py-1 rounded text-[11px] font-medium bg-slate-100 dark:bg-slate-800 text-slate-500 hover:text-slate-700 dark:hover:text-slate-300 transition-colors cursor-pointer border-0">
ESC
</button>
</div>
<div id="search-results-list" class="py-1.5 max-h-80 overflow-y-auto scrollbar-hide">
<div class="flex flex-col items-center justify-center gap-3 py-16 px-4 text-center">
<div class="w-12 h-12 rounded-full flex items-center justify-center"
style="background:var(--surface-2)">
<i data-lucide="search" class="w-6 h-6" style="color:var(--text-muted)"></i>
</div>
<div>
<p class="text-[13px] font-semibold" style="color:var(--text)">
Global Search
</p>
<p class="text-[12px] mt-1 max-w-xs" style="color:var(--text-muted)">Type to find roles, access matrix, permissions, modules, menus, staff, or tasks...</p>
</div>
</div>
</div>
<div class="px-4 py-2 flex items-center gap-3 text-[11px] border-t border-slate-200 dark:border-slate-800 text-slate-400 bg-slate-50/50 dark:bg-slate-900/50">
<span class="flex items-center gap-1">
<kbd class="px-1.5 py-0.5 rounded text-[10px] bg-slate-200 dark:bg-slate-800 text-slate-600 dark:text-slate-400 font-mono">↑↓</kbd>
Navigate
</span>
<span class="flex items-center gap-1">
<kbd class="px-1.5 py-0.5 rounded text-[10px] bg-slate-200 dark:bg-slate-800 text-slate-600 dark:text-slate-400 font-mono">↵</kbd>
Open
</span>
<span class="flex items-center gap-1">
<kbd class="px-1.5 py-0.5 rounded text-[10px] bg-slate-200 dark:bg-slate-800 text-slate-600 dark:text-slate-400 font-mono">ESC</kbd>
Close
</span>
</div>
</div>
</div>`,
    lock: `<div x-show="isLocked"
x-transition:enter="transition ease-out duration-300"
x-transition:enter-start="opacity-0 scale-95"
x-transition:enter-end="opacity-100 scale-100"
x-transition:leave="transition ease-in duration-200"
x-transition:leave-start="opacity-100 scale-100"
x-transition:leave-end="opacity-0 scale-95"
style="display: none;"
class="fixed inset-0 z-[99999] flex items-center justify-center p-4 bg-slate-950/80 backdrop-blur-xl select-none">
<div class="w-full max-w-md p-6 rounded-2xl border border-white/10 bg-slate-900/90 shadow-2xl text-center space-y-5">
<div class="relative inline-block">
<div class="w-20 h-20 mx-auto rounded-full bg-primary/20 border-2 border-primary/40 flex items-center justify-center text-primary shadow-inner">
<i data-lucide="lock" class="w-10 h-10"></i>
</div>
<span class="absolute bottom-0 right-0 w-5 h-5 rounded-full bg-amber-500 border-2 border-slate-900 animate-pulse" title="Workspace Locked"></span>
</div>
<div>
<h2 class="text-lg font-bold text-white tracking-tight">Workspace Locked</h2>
<p class="text-xs text-slate-400 mt-1">
Logged in as <span class="font-semibold text-slate-200" x-text="urls.who"></span>
</p>
</div>
<div class="p-3 rounded-lg bg-amber-500/10 border border-amber-500/20 text-amber-300 text-xs">
<p class="font-medium">Background Tasks Active</p>
<p class="text-[11px] text-amber-400/80 mt-0.5">Offline sync and notifications continue running securely.</p>
</div>
<form @submit.prevent="unlockWorkspace()" class="space-y-3">
<div class="text-left space-y-1">
<label for="ft-unlock" class="block text-xs font-semibold text-slate-300">Enter Password to Unlock</label>
<input id="ft-unlock" autocomplete="current-password" type="password"
x-model="password"
placeholder="Password"
required
class="w-full px-3.5 py-2 text-sm rounded-lg bg-slate-800/80 border border-slate-700 text-white placeholder-slate-500 focus:outline-none focus:border-primary focus:ring-1 focus:ring-primary transition-all">
</div>
<template x-if="errorMessage">
<p class="text-xs text-rose-400 font-medium" x-text="errorMessage"></p>
</template>
<button type="submit"
:disabled="isSubmitting"
class="w-full py-2.5 px-4 text-xs font-semibold rounded-lg bg-primary hover:bg-primary-dark text-white shadow-lg transition-all flex items-center justify-center gap-2">
<span x-show="!isSubmitting">Unlock Workspace</span>
<span x-show="isSubmitting">Verifying...</span>
</button>
</form>
</div>
</div>`,
    location: `<div id="location-guard-modal" class="hidden fixed inset-0 z-[99999] items-center justify-center p-4 bg-slate-900/80 backdrop-blur-sm transition-opacity">
<div class="w-full max-w-md bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800 rounded-2xl p-6 shadow-2xl relative overflow-hidden">
<div class="flex items-center justify-between mb-4">
<div class="w-10 h-10 rounded-xl bg-orange-500/10 text-orange-600 flex items-center justify-center border border-orange-200/50 dark:border-orange-900/50">
<i data-lucide="map-pin" class="w-5 h-5 stroke-[2]"></i>
</div>
<span class="ft-badge ft-badge-primary"><span class="ft-badge-dot"></span>GPS Verification</span>
</div>
<div class="space-y-1.5 mb-4">
<h2 id="loc-modal-title" class="text-base font-bold text-slate-900 dark:text-white leading-snug"> Location Access Required </h2>
<p id="loc-modal-desc" class="text-xs text-slate-500 dark:text-slate-400 leading-relaxed"> FieldTrack requires device location to verify attendance and duty presence. Please ensure location is enabled on your device and allowed in your browser. </p>
</div>
<div id="loc-insecure-warning" class="hidden mb-4 p-3 rounded-xl bg-amber-50 dark:bg-amber-950/30 border border-amber-200 dark:border-amber-900/50 text-xs text-amber-800 dark:text-amber-300 space-y-1">
<div class="flex items-center gap-1.5 font-bold">
<i data-lucide="info" class="w-4 h-4 text-amber-600 shrink-0"></i>
<span>Local Wi-Fi Network Note</span>
</div>
<p class="text-[11px] leading-relaxed text-amber-700 dark:text-amber-400"> Mobile browsers restrict high-precision GPS over unencrypted HTTP (192.168.x.x). You can tap "Continue to Dashboard" to proceed with network verification. </p>
</div>
<div id="loc-env-alert-wrap" class="hidden mb-4">
<div class="rounded-xl p-3.5 border text-xs transition-colors flex items-start gap-3 bg-amber-50 dark:bg-amber-950/30 border-amber-200 dark:border-amber-800 text-amber-800 dark:text-amber-200 " role="alert">
<div class="shrink-0 mt-0.5">
<i data-lucide="alert-circle" class="w-4 h-4"></i>
</div>
<div class="flex-1 space-y-1">
<p id="loc-env-alert-text" class="text-[11px] leading-relaxed font-medium"></p>
</div>
</div>
</div>
<div class="bg-slate-50 dark:bg-slate-800/50 border border-slate-200/80 dark:border-slate-800 rounded-xl p-3.5 mb-5">
<p class="text-[10px] font-bold text-slate-400 dark:text-slate-500 uppercase tracking-wider mb-2"> Quick Steps: </p>
<ul id="loc-modal-steps" class="text-xs text-slate-600 dark:text-slate-300 space-y-2">
<li class="flex items-start gap-2.5">
<span class="w-5 h-5 rounded-full bg-primary/10 text-primary font-bold text-[11px] flex items-center justify-center shrink-0 mt-0.5">1</span>
<span>Ensure <strong>Location / GPS</strong> is turned ON in your device quick settings.</span>
</li>
<li class="flex items-start gap-2.5">
<span class="w-5 h-5 rounded-full bg-primary/10 text-primary font-bold text-[11px] flex items-center justify-center shrink-0 mt-0.5">2</span>
<span>Tap the lock / settings icon in your browser address bar and set <strong>Location to Allow</strong>.</span>
</li>
<li class="flex items-start gap-2.5">
<span class="w-5 h-5 rounded-full bg-primary/10 text-primary font-bold text-[11px] flex items-center justify-center shrink-0 mt-0.5">3</span>
<span>Tap <strong>Verify Location</strong> below.</span>
</li>
</ul>
</div>
<div class="space-y-2">
<button type="button" class="ft-btn ft-btn-primary ft-btn-lg ft-ripple w-full justify-center !py-2.5 font-semibold shadow-xs" id="loc-modal-retry-btn" onclick="if(window.LocationGuard) window.LocationGuard.requestLocation(true);">
<i data-lucide="map-pin" class="w-3.5 h-3.5"></i> Verify Location </button>
<button type="button" id="loc-modal-settings-btn" class="hidden ft-btn ft-btn-secondary ft-btn-lg w-full justify-center" onclick="window.ftApp?.openSettings()">Open settings</button>
<div class="flex items-center justify-center pt-1">
<button type="button" onclick="if(window.LocationGuard) window.LocationGuard.bypassOrDismiss();" class="text-xs text-slate-500 hover:text-primary dark:text-slate-400 dark:hover:text-primary hover:underline cursor-pointer focus:outline-none font-medium py-1"> Continue to Dashboard &rarr; </button>
</div>
</div>
</div>
</div>`,
  };

  window.ftPanel = function (component, name, place = component.$refs.panel) {
    if (!place || place.firstChild) return;
    Alpine.mutateDom(() => { place.innerHTML = panels[name]; });
    Alpine.initTree(place.firstElementChild);
    window.htmx?.process(place);
    if (window.lucide) lucide.createIcons({ root: place });
  };

  // location_guard.js finds its dialog by id, before Alpine starts.
  if (!document.getElementById('location-guard-modal')) document.body.insertAdjacentHTML('beforeend', panels.location);
})();
