"""
Module uses skimage to detect circles reliably.

Pipeline:
1. Receive a grayscale image.
2. Perform a guassian blur and a canny edge detection transform -> edges.
3. Perform image segmentation on the edges and filter the list for a min-radius.
4. Return the list of circles, fits, etc.
"""

import numpy as np
from skimage.feature import canny
from scipy.ndimage import gaussian_filter
from skimage.measure import label, regionprops, regionprops_table
import matplotlib.pyplot as plt


from skimage import draw, morphology
from skimage.measure import centroid
from matplotlib.gridspec import GridSpec




def image_centroid(frame, radius=50, disk_thickness=10, rolling_window=20, reff=None, margin=75, average_over=100):
    """
    Calculate the image centroid for a given grayscale frame.
    """
    import pandas as pd
    import matplotlib.pyplot as plt
    centroid_ = centroid(frame)

    dev_circle = plt.Circle((int(frame.shape[0]/2), int(frame.shape[1]/2)), radius, color='blue', fill=False)
    

    fig = plt.figure(figsize=(10, 10))
    gs = GridSpec(2, 2, 
                  width_ratios=[6, 1],    # 80% width for image, 20% for y-profile
                  height_ratios=[6, 1],   # 80% height for image, 20% for x-profile
                  wspace=0.05, hspace=0.05)

    # Top: Image plot
    ax = fig.add_subplot(gs[0, 0])
    img = ax.imshow(frame, aspect='equal', origin='lower', interpolation=None)
    ax.add_patch(dev_circle)
    xprof = frame[int(centroid_[1]-int(average_over/2)):int(centroid_[1])+int(average_over/2),:].mean(axis=0).squeeze()
    yprof = frame[:, int(centroid_[0]-int(average_over/2)):int(centroid_[0])+int(average_over/2)].mean(axis=1).squeeze()

    rolling_xprof = pd.Series(xprof).rolling(rolling_window, center=True, min_periods=5).mean()
    rolling_yprof = pd.Series(yprof).rolling(rolling_window, center=True, min_periods=5).mean()

    # Bottom: Intensity profile
    ax2 = fig.add_subplot(gs[1, 0], sharex=ax)
    ax2.plot(xprof, color="red", alpha=0.5)
    ax2.plot(rolling_xprof, color="k", linestyle="-", alpha=1)

    rolling_xprof_short = rolling_xprof
    if reff:
        half_x = int(np.round(len(rolling_xprof)/2))
        xlim_lower=half_x-reff+margin
        xlim_upper=half_x+reff-margin
        ax2.axvline(xlim_lower, linestyle="--", color="gray")
        ax2.axvline(xlim_upper, linestyle="--", color="gray")
        rolling_xprof_short = rolling_xprof[xlim_lower:xlim_upper]

    xmax = rolling_xprof_short.max()
    xmin = rolling_xprof_short.min()
    ax2.axhline(xmin, linestyle="--", color="k")
    ax2.axhline(xmax, linestyle="--", color="k")

    ax2.set_xlabel(f"X-range: {xmax:.1f}-{xmin:.1f}={xmax-xmin:.1f} :: {(xmax-xmin)/xmax*100:.1f}%")
    #ax2.set_xlabel('X [px]')

    # Right: Intensity profile
    ax3 = fig.add_subplot(gs[0, 1], sharey=ax)
    ax3.plot(yprof, np.arange(0, len(yprof)), color="blue", alpha=0.5)
    ax3.plot(rolling_yprof, np.arange(0, len(yprof)), color="k", linestyle="-", alpha=1)
        
    rolling_yprof_short = rolling_xprof
    if reff:
        half_y = int(np.round(len(rolling_yprof)/2))
        ylim_lower=half_y-reff+margin
        ylim_upper=half_y+reff-margin
        ax3.axhline(ylim_lower, linestyle="--", color="gray")
        ax3.axhline(ylim_upper, linestyle="--", color="gray")
        rolling_yprof_short = rolling_yprof[ylim_lower:ylim_upper]

    ymax = rolling_yprof_short.max()
    ymin = rolling_yprof_short.min()
    ax3.axvline(ymin, linestyle="--", color="k")
    ax3.axvline(ymax, linestyle="--", color="k")
    #ax3.set_yticks([])
    ax.set_ylabel(f"Y-range: {ymax:.1f}-{ymin:.1f}={ymax-ymin:.1f} :: {(ymax-ymin)/ymax*100:.1f}%")


    #ax3.invert_xaxis()
    #ax3.invert_yaxis()
    ax3.yaxis.tick_right()
    ax.xaxis.tick_top()

    ax.scatter(centroid_[1], centroid_[0], label='centroid', marker="x", color="red")
    
    ax.axvline(centroid_[1], linestyle="--", color="k")
    ax.axhline(centroid_[0], linestyle="--", color="k")

    delta_x = np.abs((centroid_[1]-int(frame.shape[0]/2)))
    delta_y = np.abs((centroid_[0]-int(frame.shape[1]/2)))
    ax.set_title(fr"""Intensity centroid and line profiles
        $x_c$={centroid_[1]:.1f} $y_c$={centroid_[0]:.1f}
        $r$={radius} $\Delta_x$={delta_x:.2f} $\Delta_y$={delta_y:.2f}""")
    return fig, centroid_


def contrast_histogram(image, bins=256, lower_percentile_threshold=1.0):
    """
    Calculates the histogram and Weber contrast value for a given image,
    lower_percentile_threshold: percentile of lower bound to be considered as "dark pixels".
    """
    import matplotlib.pyplot as plt
    from skimage import img_as_float, exposure
    
    fig, ax = plt.subplots(figsize=(8,6))

    # Display histogram
    hist, bins_, patches = ax.hist(image.ravel(), bins=np.arange(0, 256), histtype='step', color='black')

    ax.ticklabel_format(axis='y', style='scientific', scilimits=(0, 0))
    ax.set_xlabel('Pixel intensity')
    ax.set_ylabel('Number of pixels')
    ax.set_xlim(0, 256)

    finite_range_min = bins_[:-1][hist > 0].min()
    finite_range_max = bins_[:-1][hist > 0].max()
    ax.axvline(finite_range_min, color="maroon", linestyle="--", label="dark pixels")
    ax.axvline(finite_range_max, color="gray", linestyle="--", label="finite value range")


    percentile_ = np.percentile(image, (lower_percentile_threshold))
    ax.axvline(percentile_, color="maroon", linestyle="--", label="background region")

    dark_pixels = image.ravel()[image.ravel() < percentile_]
    I_b = hist.argmax()

    I_s = hist[:int(percentile_)].argmax()
    ax.axvline(I_b, color="blue", linestyle="--", label="background value")
    ax.axvline(I_s, color="red", linestyle="--", label="dark value")
    weber_contrast = (I_b - I_s)/I_b
    ax.set_title(fr"""Feature pixels:{len(dark_pixels)/(image.shape[0]*image.shape[1])*100:.2f}%
    $C$ = {weber_contrast:.2f} $I_s=${I_s:.2f} $I_b=${I_b:.2f}""")
    fig.suptitle("Frame histogram and Weber contrast calculations")
    plt.legend()
    return fig


def detect_circle_hough(image, min_radius=400, max_radius=700):
    """
    Detect circle using Hough transform.
    """
    from skimage.transform import hough_circle, hough_circle_peaks
    from skimage.feature import canny
    from skimage.draw import circle_perimeter
    from skimage.util import img_as_ubyte


    # Load picture and detect edges
    edges = canny(image, sigma=1, low_threshold=10, high_threshold=50)

    # Detect two radii
    hough_radii = np.arange(min_radius, max_radius, 2)
    hough_res = hough_circle(edges, hough_radii)

    # Select the most prominent 3 circles
    accums, cx, cy, radii = hough_circle_peaks(hough_res, hough_radii, total_num_peaks=1)

    # Draw them
    detection = np.ones(image.shape)
    fig, ax = plt.subplots(ncols=1, nrows=1, figsize=(10, 4))
    for center_y, center_x, radius in zip(cy, cx, radii):
        circy, circx = circle_perimeter(center_y, center_x, radius, shape=image.shape)
        detection[circy, circx] = 0
    ax.imshow(detection, cmap=plt.cm.gray)
    plt.show()

def merge_regionprops_list(region_list):
    """
    Merge a list of RegionProperties objects into one combined region.
    Written by deepseek
    
    Parameters:
    region_list (list of RegionProperties): Objects to merge.
    
    Returns:
    RegionProperties: Merged region (coordinates relative to union bounding box).
                     Returns None for empty input or invalid regions.
    """
    if not region_list:
        return None
        
    # Find the union bounding box covering all regions
    min_row = min(r.bbox[0] for r in region_list)
    min_col = min(r.bbox[1] for r in region_list)
    max_row = max(r.bbox[2] for r in region_list)
    max_col = max(r.bbox[3] for r in region_list)
    
    # Handle degenerate case
    if max_row <= min_row or max_col <= min_col:
        return None
        
    # Create empty mask for the union bounding box
    height = max_row - min_row
    width = max_col - min_col
    combined_mask = np.zeros((height, width), dtype=bool)
    
    # Place each region's mask in the combined mask
    for region in region_list:
        r_start = region.bbox[0] - min_row
        r_end = r_start + (region.bbox[2] - region.bbox[0])
        c_start = region.bbox[1] - min_col
        c_end = c_start + (region.bbox[3] - region.bbox[1])
        
        # Ensure the region mask fits in the combined mask
        combined_mask[r_start:r_end, c_start:c_end] |= region.image
    
    # Compute properties of the merged region
    label_image = combined_mask.astype(np.int32)
    props = regionprops(label_image)
    return props[0] if props else None




def detect_circles(image, no_circles, min_diameter, max_diameter=np.inf, 
                   guassian_blur_sigma=1, canny_sigma=1):
    
    """
    Perform accurate circle detection using canny and skimage.label and skimage.measure.regionprops.
    Works for concentric circles.
    
    Returns:
    1. A list of circles (x, y, r) in descending order of size of the circle.
    2. List of corresponding RegionProperties.
    """
    
    ## Process image
    blurred = gaussian_filter(image, guassian_blur_sigma)
    edges = canny(blurred, sigma=canny_sigma)
    #plt.imshow(edges)
    #plt.show()
    ## Segment image
    label_img = label(edges)
    regions = regionprops(label_img)
    
    ## Filter region
    regions = [prop for prop in regions if (prop.axis_minor_length*2 > min_diameter and \
                                            prop.axis_minor_length*2 <= max_diameter)]
    regions = sorted(regions, key=lambda props: props.area, reverse=True)
    
    if len(regions)>2:
        regions = [regions[0], merge_regionprops_list(regions[1:])]
        
    
    circles = []
    regionprops_ = []
    
    ## Calculate circles for each boundingbox
    for i, props in enumerate(regions):
        
        minr, minc, maxr, maxc = props.bbox
        cx = int(np.round((maxc + minc)/2))
        cy = int(np.round((maxr + minr)/2))
        
        
        ## Radius is the maximum of the two axes.
        #radius = int(np.round(max((maxr-minr)/2, (maxc-minc)/2)))
        
        ## Radius of the enclosed circle
        #radius = int(np.round(np.sqrt((maxr - minr)**2 + (maxc - minc)**2)))
        diameter = np.mean([(maxr - minr), (maxc - minc)])
        radius = int(np.round(diameter/2))

        circles.append([cx, cy, radius])
        regionprops_.append(props)
        
    return circles[:2], regionprops_[:2]
    



def trap_detection_plot(image, circles, regions, title=None):
    colors = ["r", "b", "g", "orange", "cyan"]
    
    fig, ax = plt.subplots(figsize=(10,10))
    
    ax.imshow(image, origin="lower", interpolation=None, cmap="gist_gray")
    ax.set_xlim([0, image.shape[0]])
    ax.set_ylim([0, image.shape[1]])
    
    ## Demarkate region bounding-boxes
    for i, props in enumerate(regions):
        minr, minc, maxr, maxc = props.bbox
        bx = (minc, maxc, maxc, minc, minc)
        by = (minr, minr, maxr, maxr, minr)
        ax.plot(bx, by, linestyle='-', linewidth=0.5, color=colors[i])
        
    for i, circle in enumerate(circles):
        cx, cy, radius = circle
        radius = np.round(max((maxr-minr)/2, (maxc-minc)/2))
        circle_patch = plt.Circle((cx, cy), radius, fill=True, 
                linewidth=0.01, alpha=0.2, color=colors[i])
        ax.add_patch(circle_patch)
    ax.set_title(title)
    return fig, ax

def iterate_thresholds(image, min_diameter, max_diameter=np.inf, 
                   guassian_blur_sigma_max=3, canny_sigma_max=3):
    """
    Iterate over thresholds to arrive at the best pairwise detections.
    """
    results = {}
    for guassian_blur_sigma in np.arange(1.0, guassian_blur_sigma_max+1, 1):
        for canny_sigma in np.arange(1.0, canny_sigma_max+1, 1):
            circles, regions = detect_circles(image, 2, min_diameter, guassian_blur_sigma=guassian_blur_sigma, canny_sigma=canny_sigma)
            if len(circles) == 2:
                delx = (circles[1][0] - circles[0][0])
                dely = (circles[1][1] - circles[0][1])
                delr = (circles[1][2] - circles[0][2])

                results[(int(guassian_blur_sigma), int(canny_sigma))] = np.abs(delx) + np.abs(dely) + np.abs(delr)
    min_deviation = min(results, key = results.get)
    return {"guassian_blur_sigma":min_deviation[0], "canny_sigma":min_deviation[1]}


def define_magnification(reff, trap_dia_mm=2.8, real_pix_size=3.1):
    """ M = Image pixel size/Camera pixel size"""
    trap_dia_um = trap_dia_mm*1000
    def pix_sizer(r):
        return trap_dia_um / (2*r)
    pix_size = pix_sizer(reff)
    one_x_size_um = (trap_dia_mm*1000)/real_pix_size
    return real_pix_size/pix_size


def profile_trap_boundaries(fov_og, x,y,r, length=20, pad=25):
    """
    Fits guassian to line profiles of the trap at four places: topp-most, bottom-most, left-most, and 
    right-most points of the rectangle that inscribes the circular trap
    
    returns:
    fig, axes, packet
    packet: contains corrs (corrections) and sigmas of the fitted guassians.
    
    """
    from scipy.optimize import curve_fit
    from copy import deepcopy
    from skimage.draw import circle_perimeter

    fig, axes = plt.subplots(nrows=4, ncols=2, figsize=(16,10), 
                             gridspec_kw={"wspace":0.05, "hspace":0.5, 'width_ratios': [10, 1]},
                             sharey=True)
    
    fov = ~deepcopy(fov_og)
    
    ## Fake channels
    ch = np.zeros(shape=fov.shape, dtype=fov.dtype)
    
    rr, cc = circle_perimeter(x, y, r)
    ch[rr, cc] = 255
    
    
    def gaussian(x, mu, sigma):
        return  np.exp(-(x - mu)**2 / (2 * sigma**2))
    
    
    def guassian_fitter(profile):
        
        mu0 = np.argmax(profile)
        sigma0 = np.std(profile)*16
        
        # Fit Gaussian to profile
        popt, pcov = curve_fit(gaussian, np.arange(0, len(profile)), profile, p0=[mu0, sigma0])
        return popt
    
    ## Top
    top = fov[y+r-pad:y+r+pad, x-length:x+length]
    im1 = axes[0][0].imshow(top, aspect="auto", interpolation=None)
    axes[0][1].axhline(pad, linestyle="--", color="red")
    
    
    def profiler(profile, axis):
        profile = profile / 255
        profile = (profile - np.min(profile))
        profile = profile/np.max(profile)
        axis.plot(profile, np.arange(len(profile)))
        popt = guassian_fitter(profile)
        mu, sigma = popt
        fit_curve_left = gaussian(np.arange(len(profile)), mu, sigma) 
        axis.plot(fit_curve_left, np.arange(len(profile)), 'k--', linewidth=2, label='Gaussian Fit')  
        fit_text = f'μ = {mu:.1f}\nσ = {sigma:.1f}'
        axis.set_title(fit_text)
        return popt
    
    
    top_line_prof = top.mean(axis=1)
    top_fit = profiler(top_line_prof, axes[0][1])
    top_corr = int(np.round(top_fit[0]-pad))
    axes[0][0].set_title(fr"Top corner - $\delta={top_corr}$")
    
    
    
    ## Bottom
    bottom = fov[y-r-pad:y-r+pad, x-length:x+length]
    im2 = axes[1][0].imshow(bottom, aspect="auto", interpolation=None)
    axes[1][1].axhline(pad, linestyle="--", color="red")
    
    bottom_line_prof = bottom.mean(axis=1)
    #axes[1][1].plot(bottom_line_prof, np.arange(len(bottom_line_prof)))
    bottom_fit = profiler(bottom_line_prof, axes[1][1])
    bottom_corr = int(np.round(bottom_fit[0]-pad))
    axes[1][0].set_title(fr"Bottom corner - $\delta={bottom_corr}$")

    
    ## Left
    left = fov[y-length:y+length, x-r-pad:x-r+pad].T
    left_line_prof = left.mean(axis=1)
    #axes[2][1].plot(left_line_prof, np.arange(len(left_line_prof)))
    axes[2][1].axhline(pad, linestyle="--", color="red")
    left_fit = profiler(left_line_prof, axes[2][1])
    im3 = axes[2][0].imshow(left, aspect="auto", interpolation=None)
    
    left_corr = int(np.round(left_fit[0]-pad))
    axes[2][0].set_title(fr"Left corner - $\delta={left_corr}$")
    
    
    ## Right
    right = fov[y-length:y+length, x+r-pad:x+r+pad].T
    right_line_prof = right.mean(axis=1)
    #axes[3][1].plot(right_line_prof, np.arange(len(right_line_prof)))
    right_fit = profiler(right_line_prof, axes[3][1])
    axes[3][1].axhline(pad, linestyle="--", color="red")
        
    #print(right.shape)
    im4 = axes[3][0].imshow(right, aspect="auto", interpolation=None)
    
    right_corr = int(np.round(right_fit[0]-pad))
    axes[3][0].set_title(fr"Right corner - $\delta={right_corr}$")
    
    # left, right, bottom, top
    packet={"corrs":[left_corr, right_corr, bottom_corr, top_corr], 
            "sigmas":[left_fit[1], right_fit[1], bottom_fit[1], top_fit[1]]}
    
    plt.suptitle("Trap boundary profiles")
    return fig, axes, packet


def trap_wall_plot(image, trap, half=20, bin_deg=5):
    """
    The trap wall all the way round, from the fit of trapfit.detect_trap:
    1. the image unrolled along the wall; the fitted wall should lie on the dark line,
    2. wall radius against angle: a circle is flat, an ellipse (tilt, distortion) has two waves,
    3. wall thickness (sigma of a gaussian) against angle: thicker on one side = less sharp there.
    Angles as in centroids_plot.png: 0 right, 90 top.

    Replaces profile_trap_boundaries, which looks at 40 px of wall at four places only.
    AI generated (Claude, Anthropic), 2026-12.
    """
    from scipy.ndimage import map_coordinates
    from scipy.optimize import curve_fit

    wall = trap.wall_profile
    deg = np.arange(len(wall)) * 360 / len(wall)
    th = np.deg2rad(deg)
    off = np.arange(-half, half + 0.25, 0.5)

    def unroll(radius):
        r = radius + off[:, None]
        return map_coordinates(image.astype(float), [trap.yc + r * np.sin(th), trap.xc + r * np.cos(th)],
                               order=1, mode="constant", cval=np.nan)

    def dip(x, depth, mu, sigma, bg):
        return bg - depth * np.exp(-(x - mu)**2 / (2 * sigma**2))

    along = unroll(wall)                    ## follows the wall, so its shape does not add to the thickness
    centres = np.arange(bin_deg / 2, 360, bin_deg)
    sigma = np.full(len(centres), np.nan)
    for i, c in enumerate(centres):
        block = along[:, np.abs(deg - c) <= bin_deg / 2]
        profile = np.nanmean(block, axis=1) if np.isfinite(block).any(axis=1).all() else np.full(len(off), np.nan)
        if np.isfinite(profile).all():
            try:
                popt, _ = curve_fit(dip, off, profile, p0=[np.ptp(profile), 0, 3, np.median(profile)])
                sigma[i] = abs(popt[2]) if abs(popt[2]) < half / 2 else np.nan
            except RuntimeError:
                pass

    dev = wall - trap.r
    ellipse = 4 * np.abs(np.mean(dev * np.exp(-2j * th)))      ## longest minus shortest radius, 2-wave part

    ink, ink2, blue = "#191919", "#666666", "#257de0"
    fig, axes = plt.subplots(3, 1, figsize=(14, 9), sharex=True, layout="constrained")
    axes[0].imshow(unroll(trap.r), extent=(0, 360, -half, half), origin="lower", aspect="auto", cmap="gray")
    axes[0].plot(deg, dev, color="red", linewidth=1, linestyle="--", label="fitted wall")
    axes[0].legend(loc="upper right")
    axes[0].set(ylabel="offset (px)", title="Wall, unrolled")

    axes[1].axhline(0, color="#c2c2c2")
    axes[1].plot(deg, dev, color=blue, linewidth=1.8)
    reach = max(3, 1.15 * np.abs(dev).max())
    axes[1].set(ylabel="offset (px)", ylim=(-reach, reach),
                title=f"Shape: ellipticity {ellipse:.1f} px")

    axes[2].plot(centres, sigma, "o-", color=blue, linewidth=1.8, markersize=5)
    if np.isfinite(sigma).any():
        axes[2].set(ylim=(0, 1.3 * np.nanmax(sigma)),
                    title=f"Sharpness: {np.nanmin(sigma):.1f} to {np.nanmax(sigma):.1f} px")
    axes[2].set(ylabel="thickness σ (px)")
    axes[2].set_xticks(range(0, 361, 45), ["0°\nright", "45°", "90°\ntop", "135°", "180°\nleft", "225°",
                                           "270°\nbottom", "315°", "360°"])
    axes[2].set_xlim(0, 360)
    for ax in axes[1:]:
        ax.spines[["top", "right"]].set_visible(False)
        ax.grid(color="#e7e7e7", linewidth=0.8)
        ax.set_axisbelow(True)
    for ax in axes:
        ax.tick_params(colors=ink2)
        ax.title.set_color(ink)
    return fig


def clipped_sides(shape, trap):
    """
    Where the trap leaves the image: {"right": 12.0, ...}, percent of the wall that is outside on each
    side. Empty if the whole wall is in view. AI generated (Claude, Anthropic), 2026-12.
    """
    th = np.linspace(0, 2 * np.pi, len(trap.wall_profile), endpoint=False)
    r = trap.wall_profile + trap.wall_halfwidth
    x, y = trap.xc + r * np.cos(th), trap.yc + r * np.sin(th)
    out = {"left": x < 0, "right": x > shape[1] - 1, "bottom": y < 0, "top": y > shape[0] - 1}
    return {side: float(100 * o.mean()) for side, o in out.items() if o.any()}


def trap_rays_plot(image, trap, clipped):
    """
    The rays of the trap fit: each looks for the darkest point in a band around the first estimate of the
    wall. Blue points are used in the fit, orange ones are rejected (dust, wall outside the image).
    AI generated (Claude, Anthropic), 2026-12.
    """
    from matplotlib.collections import LineCollection
    rays, used = trap.rays, trap.rays["used"]
    direction = np.stack([np.cos(rays["angle"]), np.sin(rays["angle"])], axis=1)
    start = np.array([rays["x0"], rays["y0"]])
    segments = np.stack([start + rays["r_lo"] * direction, start + rays["r_hi"] * direction], axis=1)

    fig, ax = plt.subplots(figsize=(11, 11), layout="constrained")
    ax.imshow(image, origin="lower", cmap="gist_gray")
    ax.add_collection(LineCollection(np.stack([np.tile(start, (len(direction[::10]), 1)), segments[::10, 0]], axis=1),
                                     colors="#257de0", linewidths=0.4, alpha=0.5))
    for ok, color, label in ((used, "#257de0", "used"), (~used, "#f47230", "rejected")):
        ax.add_collection(LineCollection(segments[ok], colors=color, linewidths=0.5, alpha=0.6))
        ax.plot(rays["x"][ok], rays["y"][ok], ".", color=color, markersize=4, label=f"{label}: {ok.sum()}")
    th = np.linspace(0, 2 * np.pi, len(trap.wall_profile), endpoint=False)
    ax.plot(trap.xc + trap.wall_profile * np.cos(th), trap.yc + trap.wall_profile * np.sin(th),
            color="red", linewidth=0.8, label="fitted wall")
    ax.set_aspect("equal")
    reach = trap.r * 1.09
    ax.set_xlim(min(0, trap.xc - reach), max(image.shape[1], trap.xc + reach))
    ax.set_ylim(min(0, trap.yc - reach), max(image.shape[0], trap.yc + reach))
    ax.legend(loc="upper right")
    ax.set_title("Rays of the trap fit" + (f"\nFOV CLIPPED: {', '.join(clipped)}" if clipped else ""),
                 color="#dc3c3d" if clipped else "#191919")
    return fig
