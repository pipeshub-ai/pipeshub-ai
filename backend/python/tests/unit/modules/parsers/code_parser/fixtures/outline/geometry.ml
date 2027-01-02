(* Shapes and their measures. *)
open Printf

type point = { x : float; y : float }

type shape =
  | Circle of point * float
  | Rect of point * point

exception Degenerate of string

module Measure = struct
  let pi = 4.0 *. atan 1.0

  let area = function
    | Circle (_, r) -> pi *. r *. r
    | Rect (a, b) -> abs_float ((b.x -. a.x) *. (b.y -. a.y))

  module Units = struct
    let to_cm v = v *. 100.0
  end
end

let rec total = function
  | [] -> 0.0
  | s :: rest -> Measure.area s +. total rest

let describe s = printf "%f\n" (Measure.area s)

let check s = if Measure.area s = 0.0 then raise (Degenerate "empty")

let () = describe (Circle ({ x = 0.0; y = 0.0 }, 1.0))
